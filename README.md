# Nixbot

Nixbot is a continuous integration (CI) service for the Nix ecosystem, shipped
as a single NixOS service. It is a rewrite of
[buildbot-nix](https://github.com/nix-community/buildbot-nix), its spiritual
ancestor.

What started as a set of Buildbot plugins now runs standalone. One server
handles forge webhooks, nix-eval-jobs evaluation, builds through the local nix
daemon (offloaded via remote builders), commit statuses, and its own web
frontend.

Chat with us on Matrix:
[#nixbot:thalheim.io](https://matrix.to/#/#nixbot:thalheim.io)

## Features

- Fast, Parallel evaluation using
  [nix-eval-jobs](https://github.com/nix-community/nix-eval-jobs)
- Gitea/Github integration:
  - Login with GitHub to control builds
  - CI status notification in pull requests and on the default branch
- Embeddable SVG build-status badges for READMEs
- All builds share the same nix store for speed
- Tested with large flakes (50k flake outputs per evaluation)
- The last attribute of a build is protected from garbage collection
- Build matrix based on `.#checks` plus the `herculesCI` onPush jobs of your
  flake
- No arbitrary code runs outside of the Nix sandbox
- [hercules-ci effects](https://docs.hercules-ci.com/hercules-ci-effects/) to
  run impure CI steps i.e. deploying NixOS, with dependency ordering and named
  locks

## Getting Started

To set up nixbot, start by exploring the provided examples:

- Check out the basic setup in [example](./examples/nixbot.nix).
- The NixOS module lives in
  [nixosModules/nixbot.nix](./nixosModules/nixbot.nix).
- For local development, see
  [Local Development Guide](./docs/LOCAL_DEVELOPMENT.md).

Additionally, you can find real-world examples at the end of this document.

The service runs on one machine; to support multiple architectures and to scale
out builds, configure
[nix remote builders](https://nixos.org/manual/nix/stable/advanced-topics/distributed-builds).
For a practical NixOS example, see
[this remote builder configuration](https://github.com/Mic92/dotfiles/blob/main/machines/eve/modules/remote-builder.nix).

## Migrating from buildbot-nix

Nixbot replaces the buildbot master/worker pair with a single service. See the
[migration guide](./docs/MIGRATION.md) for the full upgrade instructions.

## Using Nixbot in Your Project

Nixbot automatically triggers builds for your project under these conditions:

- When a pull request is opened.
- When a commit is pushed to the default git branch.

It evaluates the `.#checks` attribute of your project's flake in parallel; each
attribute results in a separate build step (named
`default.checks.<system>.<name>`). You can test these builds locally using
`nix flake check -L` or
[nix-fast-build](https://github.com/Mic92/nix-fast-build).

If your flake also defines a `herculesCI` output (by hand or via
[hercules-ci-effects](https://docs.hercules-ci.com/hercules-ci-effects/)),
nixbot additionally follows
[hercules-ci-agent's evaluation
semantics](https://docs.hercules-ci.com/hercules-ci-agent/evaluation): every
`onPush.<job>.outputs` attribute is built (named `<job>.<path>`),
`outputs.effects` run as [effects](./docs/EFFECTS.md), `ciSystems` filters
per-system outputs, and the `buildDependenciesOnly`, `noBuildPhase`,
`ignoreFailure` and `requireFailure` build modifiers are honored.

If you need to build other parts of your flake, such as packages or NixOS
machines, add them to `onPush.<job>.outputs` or re-export them into the
`.#checks` output. Here are two examples to guide you:

- Using
  [flake-parts](https://github.com/Mic92/dotfiles/blob/10890601a02f843b49fe686d7bc19cb66a04e3d7/flake.nix#L139).
- A
  [plain flake example](https://github.com/nix-community/nixos-images/blob/56b52791312edeade1e6bd853ce56c778f363d50/flake.nix#L53).

### Authentication backend

Anonymous users get read-only access to public projects; private repositories
and their builds are only visible to users with access on the forge. For write
actions (restart, cancel) a login is required. Every enabled forge with OAuth
credentials configured offers a login, OIDC via `services.nixbot.oidc.enable`;
several providers can be active at once.

We have the following roles:

- Admins (hard-coded in the NixOS configuration): reload the project list,
  enable/disable projects, restart/cancel any build.
- Repo writers (forge write access): restart/cancel that repository's builds.
- PR authors: restart/cancel their own pull request's builds.

##### GitHub Integration

Nixbot uses GitHub App authentication to integrate with GitHub repositories.
This enables automatic webhook setup, check-run reporting (with a working Re-run
button), and secure authentication.

See the [GitHub documentation](./docs/GITHUB.md) for setup instructions.

##### Gitea Integration

Nixbot integrates with Gitea using access tokens for repository management and
OAuth2 for user authentication. This enables automatic webhook setup, commit
status updates, and secure authentication.

See the [Gitea documentation](./docs/GITEA.md) for setup instructions.

##### GitLab Integration

Token-based integration with per-repository webhooks and commit status updates.

See the [GitLab documentation](./docs/GITLAB.md) for setup instructions.

##### Generic OIDC Authentication

Nixbot supports generic OpenID Connect (OIDC) authentication, allowing you to
use any OIDC-compliant identity provider (Keycloak, PocketID, Authentik, etc.)
for user login.

See the [OIDC documentation](./docs/OIDC.md) for configuration details.

### Per Repository Configuration

Currently `nixbot` will look for a file named `nixbot.toml` (falling back to the
legacy `buildbot-nix.toml`) in the root of whichever branch it's currently
evaluating, parse it as TOML and apply the configuration specified. See
[examples/nixbot.toml](./examples/nixbot.toml) for a commented example with all
supported options.

`attribute` selects the flake attribute to evaluate and build. An
`[[attribute_branches]]` rule replaces it for some branches: `match` is a branch
glob, `attribute` the attribute to build instead, and `events` a subset of
`"push"` and `"pull_request"` (both when omitted). The first matching rule wins;
with no match the top-level `attribute` applies. For a pull request, `match`
tests the base branch, not the source branch. The optional `source_match` is a
glob for the pull request's source (head) branch: a rule that sets it matches
only pull requests whose base branch matches `match` and whose source branch
matches `source_match`, and never a push.

```toml
attribute = "checks"

# Dependency update pull requests build the full set.
[[attribute_branches]]
match = "main"
source_match = "update-*"
attribute = "checks"
events = ["pull_request"]

[[attribute_branches]]
match = "*"
attribute = "fastChecks"
events = ["pull_request"]
```

A newer push to a branch normally cancels ("supersedes") that branch's running
build. A `[[protect_running_branches]]` rule stops that for long builds: `match`
is a branch glob and `grace_seconds` how long a build may run before newer
pushes stop superseding it. The first matching rule wins; with no match pushes
supersede as usual. Rules apply to push events only and are read from the pushed
branch's own `nixbot.toml`; pull requests, merge-queue branches and tags are
unaffected.

```toml
[[protect_running_branches]]
match = "main"
grace_seconds = 300
```

For a push to a branch with a matching rule:

| Running build        | New push                   | Result                                                                 |
| -------------------- | -------------------------- | ---------------------------------------------------------------------- |
| none                 | X                          | X runs                                                                 |
| R, running < grace   | X                          | R is superseded, X runs                                                |
| R, running ≥ grace   | X                          | R keeps running; X waits, with a pending "waiting for build #R" status |
| R, with W waiting    | X                          | W is cancelled and reported as superseded; X waits instead             |
| R, with W waiting    | X is an ancestor of W or R | X is ignored as stale                                                  |
| R finishes (any way) | —                          | W runs; its own grace period starts then                               |

Each branch has one waiting slot, and the newest push wins it, so the next build
always tests the newest commit. Deleting the branch, closing a pull request and
cancelling the build manually still cancel a protected build (and the waiting
one, for branch deletion). The waiting commit is stored in the database, so it
survives a restart: the protected build resumes on its own and the waiting one
runs after it.

Effects run for every completed build on an `effects_branches` branch, so with
protection they run after each protected build finishes, one after another,
instead of only when a build happens to escape supersede.

By default a push or pull request whose merged tree matches an earlier build
of the same attribute reuses that build and its result. `no_reuse_branches`
lists branch globs whose pushes never do: every commit gets its own build,
evaluation and effects run, even when the tree is identical (for example a
release candidate re-cut from the same tree, whose derivations depend on the
revision). Derivations that do not depend on the commit are still substituted
from the store or cache, so only the revision-dependent ones build again. A
redelivered event for the same commit and branch still attaches to its build,
and a failed build is rebuilt as on any branch. Pull requests are never
matched, and a branch that does not match behaves exactly as before.

```toml
no_reuse_branches = ["release-candidate/*"]
```

A newer commit on the same branch supersedes a running build of that branch as
usual; use `[[protect_running_branches]]` to keep it. Builds on different
branches never cancel each other. Other branches keep reusing by tree and
attribute, so give such branches their own `[[attribute_branches]]` attribute
if a later push of the same tree to another branch must not attach to their
build.

A `[[fail_fast_branches]]` rule stops a push build after its first failed
attribute, for branches where one failure already means the build will not be
promoted. That frees evaluation and build slots sooner and reports the failure
right away. `match` is a branch glob and `mode` decides what still runs; the
first matching rule wins.

```toml
[[fail_fast_branches]]
match = "main"
mode = "cancel"
```

| Mode     | Evaluation | Attributes waiting for a slot | Attributes already building |
| -------- | ---------- | ----------------------------- | --------------------------- |
| `cancel` | stopped    | cancelled                     | killed and cancelled        |
| `drain`  | stopped    | cancelled                     | finish and report           |

A stop is triggered by an attribute that ends `failed`, `failed_eval` or
`cached_failure`; an ignored failure, a post-build step failure, an internal
error or a dependency failure does not trigger one. The build ends **failed**.
Attributes the evaluation had not reached yet get no row. Every stopped
attribute is `cancelled` with the error `stopped: fail-fast after <attr>`, and
the build summary names that attribute. Rules apply to push events only and are
read from the pushed branch's own `nixbot.toml`. Pull requests and tags are
unaffected, and restarting a build or rebuilding its failed attributes always
runs everything.

By default, effects only run on the default branch. The `build_branches`,
`effects_branches` and `effects_on_pull_requests` settings are always read from
the **default branch's** `nixbot.toml` (via `git show`) so that pull request
authors cannot grant themselves builds or effects access.

> **⚠️ Security warning:** PR effects receive the same
> `effects_per_repo_secrets` as default-branch effects. A malicious PR can
> modify the effect code to exfiltrate these secrets. Only enable
> `effects_on_pull_requests` for repositories where you trust all contributors,
> or where no secrets are configured.

## Status badges

The repository page has a "status badge" panel with copyable README markup.
Append `?branch=<name>` for a branch other than the default.

## Binary caches

To access the build results on other machines there are two options at the
moment

#### Local binary cache (harmonia)

You can set up a binary cache on the CI machine to make its nix store accessible
from other machines. Check out the README of the
[project](https://github.com/nix-community/harmonia/?tab=readme-ov-file#configuration-for-public-binary-cache-on-nixos),
for an example configuration

#### Cachix

Nixbot also supports pushing packages to cachix via the `services.nixbot.cachix`
options.

#### Attic

Nixbot does not have native support for pushing packages to
[attic](https://github.com/zhaofengli/attic) yet. However it's possible to
integrate run a systemd service as described in
[this example configuration](./examples/attic-watch-store.nix). The systemd
service watches for changes in the local nix store and uploads the contents to
the attic cache.

## Hercules CI effects

See [docs/EFFECTS.md](docs/EFFECTS.md) for CLI usage, flake reference support,
and secrets configuration.

## Incompatibilities with the lix overlay

The lix overlay overrides nix-eval-jobs with a version that doesn't work with
nixbot because of missing features and therefore cannot be used together with
the nixbot module.

Possible workaround: Don't use the overlay and only set the
`nix.package = pkgs.lix;` NixOS option.

## Alternatives

- [Garnix](https://garnix.io/) - Fully hosted, zero-config CI for flakes.
- [Hercules CI](https://hercules-ci.com/) - Hosted CI with self-hosted agents.
  Nixbot's effects system is inspired by theirs.
- [Hydra](https://github.com/NixOS/hydra) - The original Nix CI, powers
  nixos.org. Written in Perl, not recommended for new deployments.

## Real-World Deployments

See Nixbot in action in these deployments:

- [**Mic92's dotfiles**](https://github.com/Mic92/dotfiles):
  [Configuration](https://github.com/Mic92/dotfiles/blob/main/machines/eve/modules/nixbot.nix)
  | [Instance](https://buildbot.thalheim.io/)
- [**Nix-community infra**](https://nix-community.org/):
  [Configuration](https://github.com/nix-community/infra/tree/master/modules/nixos)
  | [Instance](https://nixbot.nix-community.org/)
- [**Technical University Munich**](https://dse.in.tum.de/):
  [Configuration](https://github.com/TUM-DSE/doctor-cluster-config/tree/master/modules/buildbot)
  | [Instance](https://buildbot.dse.in.tum.de/)

<!-- These instances still run the buildbot-nix ancestor; uncomment as they
migrate to nixbot:

The following instances run on GitHub:

- [**Numtide**](https://numtide.com/): [Instance](https://buildbot.numtide.com)
- [**Ngi0**](https://www.ngi.eu/ngi-projects/ngi-zero/):
  [Instance](https://buildbot.ngi.nixos.org/#/projects)

The following instances integrated with Gitea:

- **Clan infra**:
  [Configuration](https://git.clan.lol/clan/clan-infra/src/branch/main/modules/buildbot.nix)
  | [Instance](https://buildbot.clan.lol/)
-->

## Need commercial support or customization?

For commercial support, please contact [Mic92](https://github.com/Mic92/) at
joerg@thalheim.io.
