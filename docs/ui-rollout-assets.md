# Compatible UI Release Assets

A percentage rollout can route a page and its JavaScript or CSS to different
revisions. A healthy HTML response is not proof that the page can load. A rollback
can create the same failure for a tab that already loaded the newer page.

`ui/scripts/ui-release-assets.mjs` prepares two offline Docker contexts from
the exact previous and current `/usr/share/nginx/html/assets` directories and
their immutable image references:

```sh
node ui/scripts/ui-release-assets.mjs \
  previous-assets current-assets \
  registry.example/ui@sha256:PREVIOUS_DIGEST \
  registry.example/ui@sha256:CURRENT_DIGEST prepared-contexts
```

Replace both digest placeholders with verified SHA-256 digests. Extract assets
from those exact inspected images, not from an unrelated source build. Preserve
the image identities, extraction hashes and generated `prepared.json`. The
preparer does not download images, build containers or modify a service.

Both contexts use the validated current runtime and contain the same hash-checked
asset union. `rollback` preserves the previous static documents and their nginx
CSP template; `candidate` preserves the current documents and CSP template.
Different bytes at the same asset URL, symlinks, hidden files, unsafe paths,
unbounded inputs, mutable image references and existing output are refused.
Input directories remain unchanged. No customer flag or credential is involved.

## Release Gates

1. Qualify the exact current source, dependency graphs and immutable image inputs.
   Keep every normal local and hosted check, security scan and review requirement.
2. Build and scan both prepared images. Verify the manifest label, every retained
   file, the primary document/CSP bytes, installed runtime packages and image
   digests. Retained files are part of the artifact and its security review.
3. In isolated Docker, reproduce missing chunks with the unprepared image pair.
   Then load previous and current pages through both prepared revisions, including
   lazy imports after a revision switch and after rollback. Every expected asset
   must return its exact bytes, not a successful HTML fallback.
4. Stage and validate the prepared rollback image without traffic. It must retain
   the previous visible UI while serving both asset cohorts. Move the previous UI
   traffic to that compatible revision before introducing the current document.
5. Stage the candidate, verify its full asset graph, then perform the reviewed
   canary. Roll back to the prepared compatible revision on a known failure; do
   not blindly replay an unknown operation or fall back to an asset-incompatible
   revision. Preserve the original revision and all data.
6. Verify actual serving revisions/digests, protected settings, current release
   gates, health, error logs and rollback availability before release sign-off.

The preparation step is explicit and offline. It does not enable a product
feature or weaken CSP, authentication, tenancy, provider denial or cache policy.
Document retention and any later asset retirement separately; never remove a
cohort that still backs a serving or rollback revision.
