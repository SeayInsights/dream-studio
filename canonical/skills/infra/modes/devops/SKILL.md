## Output Contract

This mode is reference knowledge, not a producer of a separate artifact: it informs the
CI/CD workflow YAML, Dockerfile, and deployment configuration written directly into the
project. There is no separate report this mode writes on its own.

## Patterns

- **Reusable workflows (workflow_call)**: extract shared CI logic into a central repo; callers pass inputs and secrets. Single change propagates to all consumers.
- **OIDC federation for cloud auth**: request short-lived tokens via GitHub OIDC provider to AWS/GCP/Azure. No static credentials in secrets. Token expires with the workflow run.
- **SHA-pin all third-party actions**: tags are mutable; pin to full commit SHA and use Dependabot `package-ecosystem: github-actions` to auto-update.
- **Explicit permissions block per workflow and per job**: declare minimal set (`contents: read`, `id-token: write` for OIDC). Never rely on default repo-level GITHUB_TOKEN scope.
- **Concurrency groups on deploy workflows**: `group: deploy-${{ github.ref }}` serializes deploys per branch; `cancel-in-progress: true` for PR previews, `false` for production queuing.
- **Environment protection rules**: production environment requires human approval before deploy job proceeds. Gate via Settings -> Environments -> Required reviewers.
- **Matrix builds with fail-fast: false**: test across OS/version combinations in parallel; one failure does not cancel other matrix cells.
- **Docker multi-stage + BuildKit cache mounts**: `RUN --mount=type=cache,target=/root/.npm` speeds dep installs; multi-stage keeps final image small.
- **Artifact caching keyed on lockfile hash**: `${{ hashFiles('**/package-lock.json') }}` busts cache on dependency changes; restore-keys provide fallback partial cache.

## Anti-Patterns

- **Long-lived AWS access keys as GitHub secrets** -- static credentials never expire; a log leak grants persistent access. Use OIDC.
- **Pinning to branch or tag (uses: actions/foo@v4)** -- mutable refs allow supply-chain injection. Use full SHA.
- **Echo or print secrets in run steps** -- masking is bypassable via base64/transform. Pass secrets as env vars, never as inline command args.
- **No timeout-minutes on jobs** -- hung process consumes runner for 6 hours (GitHub default maximum). Set timeout on every job.
- **pull_request_target with untrusted fork code** -- runs with write perms and secrets; a malicious fork PR can exfiltrate all secrets. Never checkout fork code in pull_request_target without review gates.

## Gotchas

- **GITHUB_TOKEN cannot trigger downstream workflows**: a commit pushed by GITHUB_TOKEN does not start CI on that commit. Use a GitHub App token or PAT when CI must run on an automated commit.
- **Fork PRs have no secrets**: `pull_request` from a fork gets a read-only GITHUB_TOKEN and empty secret values -- by design. Gate deployment jobs on a maintainer-added label or use Environments.
- **Concurrent deploys race on shared infra**: two merges in quick succession both trigger deploy, last-write-wins on S3 or leaves partial state. Add `concurrency` group.
- **Cache poisoning via untrusted PRs**: if fork PRs can write to a shared cache key, they can inject malicious node_modules into trusted workflow runs. Scope keys or restrict cache writes to main.
- **Artifact retention and storage**: 90-day default retention. There is no documented per-run size cap -- artifacts and Packages share a *monthly* storage allowance by plan (Free 500MB, Pro 1GB, Team 2GB, Enterprise Cloud 50GB), so oversized uploads exhaust quota rather than truncating. From v4 an artifact is an immutable archive: uploading the same name twice fails the step instead of merging.

## Commands

```bash
# List open PRs before starting work
gh pr list --state open

# Check PR state before pushing to a branch
gh pr view <branch-name> --json state,title,url

# Create a PR with template body
gh pr create --title "feat: description" --body "$(cat .github/PULL_REQUEST_TEMPLATE.md)"

# View workflow run status
gh run list --limit 10
gh run view <run-id> --log

# Re-run failed jobs only
gh run rerun <run-id> --failed

# Watch a workflow run in real time
gh run watch <run-id>

# Trigger workflow manually (workflow_dispatch)
gh workflow run deploy.yml --ref main -f environment=staging

# Set a repository secret
gh secret set AWS_ROLE_ARN --body "arn:aws:iam::123456789012:role/github-actions"

# List environments
gh api repos/{owner}/{repo}/environments

# Registry-backed build cache. Use buildx explicitly: registry cache export needs
# the docker-container driver (or containerd image store), not the default docker driver.
docker buildx build \
  --cache-from type=registry,ref=ghcr.io/myorg/myapp:cache \
  --cache-to type=registry,ref=ghcr.io/myorg/myapp:cache,mode=max \
  --push \
  -t ghcr.io/myorg/myapp:latest .

# Multi-platform build and push
docker buildx build \
  --platform linux/amd64,linux/arm64 \
  --push \
  -t ghcr.io/myorg/myapp:1.2.3 .

# Create a release with auto-generated notes
gh release create v1.2.3 --generate-notes --latest

# Check branch protection rules
gh api repos/{owner}/{repo}/branches/main/protection
```

## Version Notes

- **Artifact actions**: `actions/upload-artifact` is on v7 and `actions/download-artifact` on v8 (both node24). v3 was deprecated Nov 2024 and switched off 2025-01-30 -- treat any v3 pin as broken. These move fast; re-check the current major rather than trusting this line.
- **Action runtimes**: Node 20 was removed from GitHub runners on 2026-09-23 (Node 24 has been the default since 2026-06-16). Every v4-era action (checkout, setup-node, cache, configure-aws-credentials) declares `node20` -- treat any such pin as broken and use the node24 majors (checkout v5+, setup-node v7, cache v5+).
- **OIDC with AWS**: use `aws-actions/configure-aws-credentials` v6+ (current major, node24).
- **Docker BuildKit**: enabled by default in Docker 23.0+; no need to set `DOCKER_BUILDKIT=1` explicitly on current Docker Desktop.
- **actions/cache** (v6 current): 10GB per repo at no cost, expandable pay-as-you-go on Pro/Team/Enterprise since Nov 2025. LRU eviction is evaluated hourly (was daily) once over the limit; entries unused for 7+ days are evicted regardless of size.
- **Concurrency cancel-in-progress**: added April 2021; `group` can reference any expression including `github.ref`, `github.workflow`, `github.head_ref`.
