"""Build orchestrator: change event → build record → eval → attribute
builds → aggregate result.

Wires together the repo manager (clone/worktree + PR merge), the eval
runner, the dependency-aware scheduler, the build executor, gcroots/
outputs updates, post-build steps, and effects. Status reporting is a
callback so forge integration (4.4) and the web frontend can subscribe
without coupling.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import TYPE_CHECKING, Any, Protocol

from . import (
    build_reuse,
    build_run,
    db,
    effects_run,
    gcroots,
    outputs,
    recovery,
    rerun_exec,
)
from .canceller import (
    CancellationManager,
    RegisterOutcome,
    branch_key,
    has_skip_ci_marker,
)
from .config import priority_for
from .db import BuildStatus
from .db_gen import builds as builds_q
from .db_gen import deferred as deferred_q
from .db_gen import events as ev_q
from .db_gen import maintenance as q
from .deliver import TAG_KIND
from .effects import EffectsBackend, NixEffects
from .effects_state import TaskTokens
from .events import (
    BuildResult,
    ChangeEvent,
    EvalReport,
    NullStatusReporter,
    RepoInfo,
    StatusReporter,
    event_for_build,
)
from .executor import (
    LogWriter,
    PrioritySemaphore,
    attribute_log_path,
    build_log_dir,
    effect_run_log_path,
)
from .forge import ForgeError
from .gitrepo import GitError, MergeConflictError, pr_refspec
from .repo_config import CONFIG_FILENAMES
from .repo_config import BranchConfig as RepoBranchConfig
from .web.logs import LogRegistry
from .work_queue import WorkQueue

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from contextlib import AbstractAsyncContextManager
    from pathlib import Path

    import asyncpg

    from .build_scheduler import BuildOutcome, FailedBuildCache
    from .config import BuildStoreConfig, Config
    from .db import BuildRecord
    from .db_gen.models import DeferredChange
    from .gitrepo import FetchCredentials, RepoManager
    from .models import NixEvalJobSuccess
    from .nix_eval import (
        EvalResult,
        EvalSettings,
        JobBatchCallback,
        StderrLineCallback,
    )
    from .repo_config import BranchConfig, FailFastMode
    from .running_effect import RunningEffect
    from .upload import Uploader
    from .workload_identity import EffectIdentity, IdentityIssuer

    GcrootRegistrar = Callable[[Path, str, str, str], Awaitable[None]]
    OutputWriter = Callable[[Path, str, str, str, str, str, str], Path]

logger = logging.getLogger(__name__)


def default_effects() -> EffectsBackend:
    return NixEffects()


class CheckoutError(Exception):
    """Fetching or checking out a change failed before any build record
    existed: git failed, or minting a fresh forge token for it did. The
    caller retries `transient` failures and otherwise records the
    failure with `Orchestrator.fail_change`, so the head never ends up
    with no build and no status."""

    def __init__(self, error: GitError | ForgeError) -> None:
        super().__init__(f"checkout failed: {error}")
        self.transient = error.transient


class EvalRunnerLike(Protocol):
    """What the orchestrator needs from nix_eval.EvalRunner."""

    async def run(
        self,
        worktree_path: Path,
        branch_config: BranchConfig,
        settings: EvalSettings,
        on_jobs: JobBatchCallback | None = None,
        on_stderr_line: StderrLineCallback | None = None,
    ) -> EvalResult: ...


class AttributeExecutor(Protocol):
    """What the orchestrator needs from executor.NixBuildExecutor."""

    async def build_attribute(  # noqa: PLR0913
        self,
        build_key: object,
        job: NixEvalJobSuccess,
        log_writer: LogWriter,
        cwd: Path,
        cancel_event: asyncio.Event | None = None,
        on_start: Callable[[], Awaitable[bool]] | None = None,
        on_built: Callable[[str], None] | None = None,
        identity: EffectIdentity | None = None,
        stop_queued: asyncio.Event | None = None,
        store: BuildStoreConfig | None = None,
    ) -> BuildOutcome: ...


@dataclass
class Orchestrator:
    config: Config
    pool: asyncpg.Pool
    repos: RepoManager
    eval_runner: EvalRunnerLike
    executor: AttributeExecutor
    # Mints the eval's build store tokens.
    identity_issuer: IdentityIssuer | None = None
    reporter: StatusReporter = field(default_factory=NullStatusReporter)
    uploaders: list[Uploader] = field(default_factory=list)
    # Project id -> cache. Scoped so one project's failures cannot
    # affect another's builds.
    failed_build_cache: Callable[[int], FailedBuildCache] | None = None
    # build id -> cancel event, set by the cancellation manager.
    cancel_events: dict[int, asyncio.Event] = field(default_factory=dict)
    # (build id, attr) -> cancel event for a single queued/running
    # attribute. Registered for the lifetime of the executor job.
    attr_cancel_events: dict[tuple[int, str], asyncio.Event] = field(
        default_factory=dict
    )
    running_effects: dict[tuple[int, str, str], RunningEffect] = field(
        default_factory=dict
    )
    # Event effects by run id, apart from onPush so an effects restart
    # of a build never touches them.
    # Injectable, default_effects is late-bound so tests can replace it.
    effects: EffectsBackend = field(default_factory=lambda: default_effects())  # noqa: PLW0108
    register_gcroot: GcrootRegistrar = gcroots.register_gcroot
    write_output_path: OutputWriter = outputs.write_output_path
    # Store-path validity probe for eval reuse. Injectable for tests.
    check_store_paths: Callable[[list[str]], Awaitable[set[str]]] = (
        recovery.check_store_paths
    )
    canceller: CancellationManager = field(default_factory=CancellationManager)
    # Live log fan-out for the web frontend's SSE endpoints.
    log_registry: LogRegistry = field(default_factory=LogRegistry)
    # Per-run bearer tokens for the hercules state API.
    task_tokens: TaskTokens = field(default_factory=TaskTokens)
    # Second contexts attached to an in-flight build, for status fan-out.
    linked_events: dict[int, list[ChangeEvent]] = field(default_factory=dict)
    # Caps concurrent evaluations to bound memory use. Served by build
    # priority when one is configured.
    eval_slots: asyncio.Semaphore | PrioritySemaphore = field(init=False)
    # Pulsed on every release_run().
    _run_released: asyncio.Event = field(default_factory=asyncio.Event)
    # Re-enqueues a deferred change (its stored ChangeRequest payload)
    # once its blocking build finished. Set by the service.
    release_deferred: Callable[[dict[str, Any]], Awaitable[None]] | None = None

    def __post_init__(self) -> None:
        priority = self.config.build_priority
        if priority is None:
            self.eval_slots = asyncio.Semaphore(self.config.eval_concurrency)
        else:
            self.eval_slots = PrioritySemaphore(
                self.config.eval_concurrency,
                age_step_seconds=priority.age_step_seconds,
            )

    def eval_slot(self, event: ChangeEvent) -> AbstractAsyncContextManager[None]:
        """Hold one evaluation slot, taken by the build's priority."""
        if isinstance(self.eval_slots, PrioritySemaphore):
            return self.eval_slots.slot(priority_for(self.config.build_priority, event))
        return self.eval_slots

    def release_run(self, build_id: int) -> None:
        self.cancel_events.pop(build_id, None)
        released, self._run_released = self._run_released, asyncio.Event()
        released.set()

    async def finish_tracking(self, build_id: int) -> None:
        """A run of the build ended: stop tracking it and release the
        changes deferred behind it."""
        self.canceller.complete(build_id)
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            # Shutdown: the build stays resumable, and whoever finishes
            # it after recovery releases them.
            return
        try:
            await self.release_deferred_behind(build_id)
        except Exception:
            logger.exception(
                "releasing deferred changes failed", extra={"build_id": build_id}
            )

    async def release_deferred_behind(self, build_id: int) -> None:
        for row in await deferred_q.deferred_changes_blocked_by(
            self.pool, blocked_by_build_id=build_id
        ):
            await self.release_deferred_change(row)

    async def release_deferred_change(self, row: DeferredChange) -> None:
        """Re-enqueue a deferred change. The row stays until the
        released change is dispatched (see _claim_deferred), so a crash
        in between neither loses it nor lets recovery start the build."""
        if self.release_deferred is None:
            return
        logger.info(
            "releasing deferred change",
            extra={"build_id": row.build_id, "context": row.context_key},
        )
        await self.release_deferred(json.loads(row.change))

    async def cancel_deferred_build(self, repo: RepoInfo, build_id: int) -> None:
        """A deferred build that will not run (replaced by a newer push,
        or its branch deleted): cancelled and reported like a stale
        one."""
        build = await builds_q.get_build(self.pool, id_=build_id)
        if build is None or build.status != BuildStatus.PENDING:
            return
        await db.set_build_status(self.pool, build_id, BuildStatus.CANCELLED)
        await self.reporter.build_finished(
            event_for_build(repo, build),
            build,
            BuildResult(BuildStatus.CANCELLED, build.status_generation, []),
        )

    async def cancel_deferred_branch(self, repo: RepoInfo, branch: str) -> None:
        """Branch deleted: drop its waiting change."""
        for build_id in await deferred_q.delete_deferred_for_branch(
            self.pool, project_id=repo.id, branch=branch
        ):
            await self.cancel_deferred_build(repo, build_id)

    async def wait_idle(self, build_id: int) -> None:
        """Return once no run owns build_id (holds its cancel_events slot)."""
        while build_id in self.cancel_events:
            await self._run_released.wait()

    def _log_dir(self, build_id: int) -> Path:
        return build_log_dir(self.config.state_dir, build_id)

    async def drop_effects(self, build_id: int, names: list[str] | None) -> None:
        """Cancel the build's effect tasks, then delete their rows, logs
        and queued items so rediscovery starts clean. `names` narrows
        this to some onPush effects."""
        await rerun_exec.cancel_running_effects(self, build_id, names)
        await self.reset_effect_logs(build_id, names)
        await q.drop_effects_for_rerun(self.pool, build_id=build_id, names=names)

    async def cancel_effects(
        self, build_id: int, kind: str, names: list[str] | None
    ) -> list[tuple[str, str]]:
        """Stop live effects without re-running them. Returns the rows
        that were cancelled."""
        if names is None:
            await rerun_exec.cancel_running_effects(self, build_id, None)
        else:
            await rerun_exec.cancel_running(self, build_id, kind, names)
        rows = await q.cancel_effects(
            self.pool, build_id=build_id, kind=kind, names=names
        )
        return [(r.kind, r.name) for r in rows]

    async def reset_build_for_restart(self, build_id: int, attr: str | None) -> None:
        if attr is None:
            await self.drop_effects(build_id, None)
        await q.reset_build_for_restart(self.pool, build_id=build_id, attr=attr)
        await self.reset_build_logs(build_id, attr)

    async def reset_build_logs(self, build_id: int, attr: str | None) -> None:
        """Drop the previous run's log files when a build is reset to
        pending. A full restart (attr None) also re-runs effects, so it
        clears the whole build log directory and the effect logs. A
        single-attribute restart removes only that attribute's log."""
        if attr is None:
            shutil.rmtree(self._log_dir(build_id), ignore_errors=True)
        else:
            attribute_log_path(self.config.state_dir, build_id, attr).unlink(
                missing_ok=True
            )

    async def reset_effect_logs(
        self, build_id: int, names: list[str] | None = None
    ) -> None:
        """Drop effect log files when a build's effects are reset.
        `names` limits the cleanup to those effects."""
        for run_id in await q.build_effect_run_ids(
            self.pool, build_id=build_id, names=names
        ):
            effect_run_log_path(self.config.state_dir, run_id).unlink(missing_ok=True)

    async def reset_effect_run_log(self, run_id: int) -> None:
        effect_run_log_path(self.config.state_dir, run_id).unlink(missing_ok=True)

    def gcroots_dir(self, build: BuildRecord) -> Path:
        return self.config.state_dir / "eval-gcroots" / str(build.id_)

    async def default_branch_repo_config(
        self,
        repo: RepoInfo,
        credentials: FetchCredentials | None = None,
        *,
        fetch: bool = False,
    ) -> RepoBranchConfig:
        """Read `nixbot.toml` from the repo's default branch in the
        central clone. The default branch is the trust anchor: PRs must
        not grant themselves effects or extra branch builds.
        `refs/heads/` prefix: a bare branch name would resolve a
        same-named tag first."""
        ref = f"refs/heads/{repo.default_branch}"
        if fetch:
            await self.repos.fetch(
                repo.key, repo.clone_url, [f"+{ref}:{ref}"], credentials
            )
        config_text = None
        for filename in CONFIG_FILENAMES:
            config_text = await self.repos.show_file(
                repo.key, ref, filename, credentials=credentials
            )
            if config_text is not None:
                break
        return RepoBranchConfig.loads(config_text)

    async def handle_change_event(
        self, event: ChangeEvent, credentials: FetchCredentials | None = None
    ) -> BuildRecord | None:
        """Full lifecycle for one change event. Returns the build record
        (None when the checkout failed before a build existed)."""
        repo = event.repo

        if has_skip_ci_marker(event.commit_message):
            logger.info(
                "skipping build due to [skip ci] marker",
                extra={"repo": repo.name, "commit": event.commit_sha},
            )
            return None

        # Fetch and create the per-build worktree; PR head is merged
        # into the base branch locally. PR refs are fetched per PR:
        # fetching all of them is unbounded on PR-heavy repos.
        refspecs = ["+refs/heads/*:refs/heads/*"]
        if event.pr_number is not None:
            refspecs.append(pr_refspec(repo.forge, event.pr_number))
        try:
            await self.repos.fetch(repo.key, repo.clone_url, refspecs, credentials)
            worktree = await self.repos.checkout_for_build(
                repo.key,
                f"{repo.id}-{event.commit_sha[:12]}",
                base_commit=event.base_sha or event.commit_sha,
                head_commit=event.commit_sha if event.base_sha else None,
                credentials=credentials,
            )
        except MergeConflictError as e:
            # Merge conflict: failed build, status on the head SHA.
            return await self.fail_change(event, str(e))
        except (GitError, ForgeError) as e:
            raise CheckoutError(e) from e

        try:
            tree_hash = await worktree.tree_hash()
            # Rules come from the build worktree, like `attribute`: a
            # PR can test its own rule change.
            repo_config = RepoBranchConfig.load(worktree.path)
            attribute = repo_config.resolve_attribute(
                event.branch,
                is_pull_request=event.pr_number is not None,
                head_ref=event.head_ref,
            )
            build, created = await db.get_or_create_build(
                self.pool,
                repo.id,
                tree_hash,
                event.commit_sha,
                event.branch,
                pr_number=event.pr_number,
                pr_author=event.pr_author,
                actor=event.actor,
                attribute=attribute,
            )
            await self._dispatch_build(
                event,
                build,
                created=created,
                tree_hash=tree_hash,
                worktree_path=worktree.path,
                branch_config=repo_config,
                credentials=credentials,
            )
            return build
        finally:
            await self.repos.remove_worktree(worktree)

    async def fail_change(self, event: ChangeEvent, error: str) -> BuildRecord:
        """A failed build for a change that never got a tree hash (merge
        conflict, or a checkout that kept failing). The failure is
        reported on the head SHA."""
        build = await db.create_failed_build(
            self.pool,
            event.repo.id,
            event.commit_sha,
            event.branch,
            error,
            pr_number=event.pr_number,
            pr_author=event.pr_author,
        )
        await self.reporter.eval_finished(
            event, build, EvalReport(success=False, error=error)
        )
        await self.reporter.build_finished(
            event, build, BuildResult(BuildStatus.FAILED, 0, [])
        )
        return build

    async def _dispatch_build(  # noqa: PLR0913
        self,
        event: ChangeEvent,
        build: BuildRecord,
        *,
        created: bool,
        tree_hash: str,
        worktree_path: Path,
        branch_config: BranchConfig | None = None,
        credentials: FetchCredentials | None,
    ) -> None:
        """Decide what this event means for the (possibly shared) build:
        reuse a terminal result, drop a stale event, attach to an
        in-flight build, or run it."""
        repo = event.repo
        key = branch_key(event.branch, event.pr_number)
        if event.released_from_deferral and not await self._claim_deferred(
            event, build, key
        ):
            return
        protect_grace = self._protect_grace(event, branch_config)
        # A branch push reusing a PR build already shed the PR identity
        # (and took over the branch field) in get_or_create_build.
        # Checked before the reuse branch too: a stale redelivery
        # matching an old terminal build must not supersede the
        # in-flight build.
        incoming_stale = await self._incoming_stale(
            event, key, deferral=protect_grace is not None
        )

        if not created and build.status in (
            BuildStatus.SUCCEEDED,
            BuildStatus.FAILED,
        ):
            await build_reuse.reuse_terminal_build(
                self,
                event,
                build,
                key,
                tree_hash,
                worktree_path=worktree_path,
                credentials=credentials,
                incoming_stale=incoming_stale,
                protect_grace=protect_grace,
            )
            return

        in_flight = build.id_ in self.cancel_events
        rebuild = created or (
            not in_flight
            and (event.released_from_deferral or build.status == BuildStatus.CANCELLED)
        )
        if rebuild or in_flight:
            cancel_event = self.cancel_events.setdefault(build.id_, asyncio.Event())
        else:
            # Not running here (e.g. crashed build awaiting recovery):
            # a stored entry would block its rerun.
            cancel_event = asyncio.Event()
        blocker = self.canceller.running_build_for(repo.id, key)
        outcome = self.canceller.register(
            repo.id,
            key,
            build.id_,
            tree_hash,
            build.attribute,
            event.commit_sha,
            cancel_event,
            incoming_is_ancestor_of_running=incoming_stale,
            protect_grace=protect_grace,
            # A rebuild starts now. Otherwise the stored start, so a
            # recovering build keeps its clock.
            started_at=None if rebuild else build.started_at,
        )
        if outcome == RegisterOutcome.STALE:
            if rebuild:
                self.release_run(build.id_)
            if created or event.released_from_deferral:
                await db.set_build_status(self.pool, build.id_, BuildStatus.CANCELLED)
                await self.reporter.build_finished(
                    event,
                    build,
                    BuildResult(BuildStatus.CANCELLED, build.status_generation, []),
                )
            return
        if outcome == RegisterOutcome.DEFERRED and rebuild and blocker is not None:
            await self._defer(event, build, key, blocker)
            return
        if not rebuild:
            await build_reuse.attach_linked_event(self, event, build)
            return
        try:
            await self._run_build(
                event,
                build,
                worktree_path,
                branch_config,
                credentials,
                fail_fast=self._fail_fast(event, branch_config),
            )
        finally:
            await self.finish_tracking(build.id_)
            self.release_run(build.id_)
            self.linked_events.pop(build.id_, None)

    def _protect_grace(
        self, event: ChangeEvent, branch_config: BranchConfig | None
    ) -> timedelta | None:
        """Branch pushes only. Deferral re-enqueues the queued change,
        so events without one are never deferred."""
        if (
            branch_config is None
            or event.change is None
            or event.pr_number is not None
            or event.tag is not None
        ):
            return None
        seconds = branch_config.protect_grace(event.branch)
        return None if seconds is None else timedelta(seconds=seconds)

    def _fail_fast(
        self, event: ChangeEvent, branch_config: BranchConfig | None
    ) -> FailFastMode | None:
        """Branch pushes only. Restarts never get here: they ask for
        full results."""
        if (
            branch_config is None
            or event.pr_number is not None
            or event.tag is not None
        ):
            return None
        return branch_config.fail_fast(event.branch)

    async def _incoming_stale(
        self, event: ChangeEvent, key: str, *, deferral: bool
    ) -> bool:
        """Out-of-order delivery check: an event whose commit is an
        ancestor of the context's running build is stale. With
        `deferral`, so is an ancestor of the change waiting behind it."""
        running_commit = self.canceller.running_commit_for(event.repo.id, key)
        if (
            running_commit is not None
            and running_commit != event.commit_sha
            and await build_reuse.is_ancestor(
                self, event.repo.key, event.commit_sha, running_commit
            )
        ):
            return True
        if not deferral:
            return False
        deferred = await deferred_q.get_deferred_change(
            self.pool, project_id=event.repo.id, context_key=key
        )
        if deferred is None:
            return False
        deferred_commit = json.loads(deferred.change)["commit_sha"]
        if deferred_commit == event.commit_sha:
            return False
        return await build_reuse.is_ancestor(
            self, event.repo.key, event.commit_sha, deferred_commit
        )

    async def _claim_deferred(
        self, event: ChangeEvent, build: BuildRecord, key: str
    ) -> bool:
        """A released change runs only while it still holds its slot:
        a newer push may have replaced it, a branch delete dropped it, or
        a redelivered release already ran it."""
        claimed = await deferred_q.delete_deferred_change(
            self.pool, project_id=event.repo.id, context_key=key, build_id=build.id_
        )
        # Cancelled by hand while it waited: stays cancelled.
        return claimed == 1 and build.status == BuildStatus.PENDING

    async def _defer(
        self, event: ChangeEvent, build: BuildRecord, key: str, blocker: int
    ) -> None:
        """Park the change behind the context's protected build. The
        build stays pending until finish_tracking releases it."""
        self.release_run(build.id_)
        if build.status == BuildStatus.CANCELLED:
            await db.set_build_status(self.pool, build.id_, BuildStatus.PENDING)
        replaced = await deferred_q.upsert_deferred_change(
            self.pool,
            project_id=event.repo.id,
            context_key=key,
            build_id=build.id_,
            blocked_by_build_id=blocker,
            change=json.dumps(event.change),
        )
        if replaced is not None:
            await self.cancel_deferred_build(event.repo, replaced)
        blocked_by = await builds_q.get_build(self.pool, id_=blocker)
        if blocked_by is not None:
            await self.reporter.build_deferred(event, build, blocked_by)
        if self.canceller.running_build_for(event.repo.id, key) != blocker:
            # The blocker finished while the row was written, after its
            # finish_tracking looked for rows to release.
            await self.release_deferred_behind(blocker)

    async def run_build(
        self,
        event: ChangeEvent,
        build: BuildRecord,
        worktree_path: Path,
        credentials: FetchCredentials | None = None,
    ) -> None:
        """Evaluate and build. Every attribute completion is one
        transactional DB write, then the result is re-aggregated."""
        await self._run_build(event, build, worktree_path, None, credentials)

    async def _run_build(  # noqa: PLR0913
        self,
        event: ChangeEvent,
        build: BuildRecord,
        worktree_path: Path,
        branch_config: BranchConfig | None,
        credentials: FetchCredentials | None,
        *,
        fail_fast: FailFastMode | None = None,
    ) -> None:
        """Without `branch_config` (restarts) it is read from the
        worktree. Either way the attribute is the one stored on the
        build: the row's branch and PR number may have changed since, so
        resolving it again could select another attribute."""
        if branch_config is None:
            branch_config = RepoBranchConfig.load(worktree_path)
        branch_config = branch_config.model_copy(update={"attribute": build.attribute})
        await build_run.run_build(
            self,
            event,
            build,
            worktree_path,
            branch_config,
            credentials,
            fail_fast=fail_fast,
        )

    async def deliver_events(
        self, event: ChangeEvent, build: BuildRecord, *, finished: bool = True
    ) -> None:
        """Queue onEvent deliveries for a settled build. The service
        matches them against the default branch (deliver.py). A reused
        build (finished=False) already had its build_finished."""
        queue = WorkQueue(self.pool)
        subject = (
            f"pr-{event.pr_number}"
            if event.pr_number is not None
            else f"branch-{build.branch}"
        )
        key = f"deliver-{build.project_id}-{subject}"
        base = {
            "build_id": build.id_,
            "actor": event.actor,
            "pr_number": event.pr_number,
            "once": True,
        }
        if event.pr_number is not None and build.status == BuildStatus.SUCCEEDED:
            await queue.enqueue("deliver", key, {"kind": "pull_request", **base})
        if finished and build.status in (BuildStatus.SUCCEEDED, BuildStatus.FAILED):
            previous = await ev_q.previous_finished_status(
                self.pool, build_id=build.id_
            )
            failed = await ev_q.failed_attr_names(self.pool, build_id=build.id_)
            await queue.enqueue(
                "deliver",
                key,
                {
                    "kind": "build_finished",
                    **base,
                    "rev": event.commit_sha,
                    "previous_status": previous,
                    "failed_attrs": list(failed),
                },
            )

    async def deliver_tag(
        self, event: ChangeEvent, build: BuildRecord, status: str
    ) -> None:
        """Queue a tag push's onPush effects once its tree built green.
        They run against the tagged commit, see deliver.py. No-op for
        other events."""
        if event.tag is None or status != BuildStatus.SUCCEEDED:
            return
        await WorkQueue(self.pool).enqueue(
            "deliver",
            f"deliver-{build.project_id}-tag-{event.tag}",
            {
                "kind": TAG_KIND,
                "build_id": build.id_,
                "actor": event.actor,
                "tag": event.tag,
                "rev": event.commit_sha,
            },
        )

    async def refresh_schedules(self, event: ChangeEvent) -> None:
        """Queue `onSchedule` re-discovery after a successful
        default-branch build. The service's scheduled-effects loop only
        sweeps what the executor stores."""
        if event.pr_number is not None or event.branch != event.repo.default_branch:
            return
        await WorkQueue(self.pool).enqueue(
            "refresh-schedules",
            f"schedules-{event.repo.id}",
            {"project_id": event.repo.id, "rev": event.commit_sha},
        )

    def rerun_worktree(
        self,
        info: RepoInfo,
        build: BuildRecord,
        prefix: str,
        credentials: FetchCredentials | None,
    ) -> AbstractAsyncContextManager[tuple[ChangeEvent, Path]]:
        """Event reconstruction plus a fresh worktree at the recorded
        commit. Shared by the rerun paths."""
        return rerun_exec.rerun_worktree(self, info, build, prefix, credentials)

    async def rerun_pending_attributes(
        self,
        info: RepoInfo,
        build: BuildRecord,
        pending_jobs: list[NixEvalJobSuccess],
        credentials: FetchCredentials | None = None,
    ) -> None:
        """Re-run only the pending attributes of an existing build using
        the stored eval results — no re-evaluation (attribute restarts
        and crash recovery)."""
        await rerun_exec.rerun_pending_attributes(
            self, info, build, pending_jobs, credentials
        )

    async def rerun_effects(
        self,
        info: RepoInfo,
        build: BuildRecord,
        credentials: FetchCredentials | None = None,
        only: str | None = None,
    ) -> None:
        """Effects-only restart: fresh worktree at the recorded commit,
        attributes untouched. `only` narrows the rerun to one effect."""
        await rerun_exec.rerun_effects(self, info, build, credentials, only)

    async def maybe_run_effects(  # noqa: PLR0913
        self,
        event: ChangeEvent,
        build: BuildRecord,
        worktree_path: Path,
        credentials: FetchCredentials | None = None,
        *,
        only: list[str] | None = None,
        force_run: bool = False,
    ) -> None:
        await effects_run.maybe_run_effects(
            self,
            event,
            build,
            worktree_path,
            credentials,
            only=only,
            force_run=force_run,
        )

    async def run_effect_item(
        self,
        info: RepoInfo,
        build: BuildRecord,
        name: str,
        kind: str = "push",
        credentials: FetchCredentials | None = None,
    ) -> None:
        """Dispatcher entry for one queued effect."""
        await effects_run.run_effect_item(self, info, build, name, kind, credentials)

    async def post_effects_summary(
        self, event: ChangeEvent, build: BuildRecord
    ) -> None:
        """Post the aggregate effects status once none is still pending;
        the last settled effect (or crash recovery) reports it."""
        await effects_run.post_effects_summary(self, event, build)

    @asynccontextmanager
    async def open_log(self, build_id: int, attr: str) -> AsyncIterator[LogWriter]:
        """LogWriter registered for live streaming. Closed and
        unregistered on exit."""
        path = attribute_log_path(self.config.state_dir, build_id, attr)
        writer = LogWriter(path=path, size_limit=self.config.log_size_limit)
        self.log_registry.register(build_id, attr, writer)
        try:
            yield writer
        finally:
            await writer.close()
            self.log_registry.unregister(build_id, attr)

    @asynccontextmanager
    async def open_effect_log(self, run_id: int) -> AsyncIterator[LogWriter]:
        """Same for an effect run of any kind, keyed by its row id."""
        path = effect_run_log_path(self.config.state_dir, run_id)
        writer = LogWriter(path=path, size_limit=self.config.log_size_limit)
        self.log_registry.register_effect(run_id, writer)
        try:
            yield writer
        finally:
            await writer.close()
            self.log_registry.unregister_effect(run_id)

    async def finish_linked(
        self,
        build: BuildRecord,
        result: BuildResult,
        *,
        eval_success: bool | None = None,
    ) -> None:
        """Final status fan-out for second contexts attached to this
        build. eval_success is None when no eval result exists."""
        await build_reuse.finish_linked(self, build, result, eval_success=eval_success)

    async def post_process_skipped(
        self, event: ChangeEvent, skipped: list[tuple[str, str]]
    ) -> None:
        """Gcroots/outputs updates for built or skipped-as-local
        attributes (push events only)."""
        await build_reuse.post_process_skipped(self, event, skipped)
