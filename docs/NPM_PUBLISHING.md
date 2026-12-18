# Publishing the Vibecrafted npm launcher

The package exposes `vibecrafted-npm` on macOS and Linux. The command delegates
to the site-installed `vibecrafted` on PATH. The official installer owns runtime
and app updates and verifies their signatures and SHA-256 checksums. npm
distributes four files (launcher, manifest, README, license) with zero runtime
dependencies and zero lifecycle hooks.

## One-time maintainer setup

1. Land this workflow on the protected `main` branch of `Loctree/vibecrafted`.
   In GitHub, create the `npm-publish` environment. Allow deployments only
   from the branch `main`, require a release reviewer, and disable bypass of
   protection rules. Keep reviewed changes required on `main`. The workflow
   checks the environment's reviewer and branch policies before granting OIDC.
2. If the name has never been published, bootstrap it once from the reviewed
   stable tag with the npm maintainer's interactive 2FA. Run
   `npm pack --ignore-scripts` in `distribution/npm` at that tag, inspect the
   four files, and publish that exact tarball with `npm publish ./vibecrafted-X.Y.Z.tgz --access public --ignore-scripts`
   (substitute the tag version). npm's trusted-publisher settings are on the
   package page. If the bootstrap used the stable version, the first OIDC
   publish is the next stable version because npm versions are immutable.
3. On npmjs.com, open `vibecrafted` → Settings → Trusted Publisher → GitHub Actions.
   Enter the following case-sensitive values.

   | Field                | Value                  |
   | -------------------- | ---------------------- |
   | Organization or user | `Loctree`              |
   | Repository           | `vibecrafted`          |
   | Workflow filename    | `npm-publish.yml`      |
   | Environment name     | `npm-publish`          |
   | Allowed actions      | Enable **npm publish** |

   Create the trust entry within two days of the first OIDC publish so it can
   be validated before expiry. After a successful OIDC publish, set Publishing
   access to **Require two-factor authentication and disallow tokens**.

## Each release

Use the usual `make version-bump VERSION=X.Y.Z` path and
`make release-version-gate`. For the npm release, run **Publish Vibecrafted npm
launcher** manually from protected `main` with `vX.Y.Z`, then review the
environment deployment. Tag a commit on the first-parent history of `main`
(for a merged release branch, tag the merge commit on `main`). The tag, its
npm manifest and both `VERSION` files must agree.

The verify job builds the tarball from the tag's source. The publish job uses the
exact uploaded tarball and short-lived OIDC credentials. npm provenance records
the workflow run and dispatch revision. The verify job logs the package source
tag and commit separately.

- [npm trusted publishing](https://docs.npmjs.com/trusted-publishers/)
- [GitHub environment protection](https://docs.github.com/en/actions/how-tos/deploy/configure-and-manage-deployments/manage-environments)
