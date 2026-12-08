---
name: git-dev-workflow
description: >-
  Enforce a structured Git development workflow with dedicated feature branches,
  atomic commits, local test verification, and pull requests to the main branch
  via GitHub CLI (gh). Use when developing new code, fixing bugs, or preparing
  tested changes to be submitted to the main branch.
---

# Git Development Workflow

Follow this workflow for all new code development and submissions to the main branch.

## 1. Branch Isolation

Never develop or commit new changes directly on the default branch (`main` or `master`).

1. Check the current branch and repository status before editing files:
   ```bash
   git status
   git branch --show-current
   ```
2. Determine the repository's default branch (typically `main` or `master`).
3. If you are on the default branch—or starting an unrelated task—create and switch to a new descriptive branch before making changes:
   ```bash
   git switch -c <type>/<short-description>
   ```
   Examples: `feat/user-profile-cache`, `fix/event-banner-refresh`, `refactor/session-cleanup`.
4. If you are already on a task-specific feature branch, verify that it belongs to the current task before committing to it.

## 2. Atomic Commits

Maintain a clean, atomic commit history throughout development:

- Make each commit represent a single, cohesive logical unit of change (do not bundle unrelated bug fixes, refactors, features, or formatting into one commit).
- Stage files or hunks selectively rather than blindly running `git add .` when multiple concerns are modified.
- Review staged changes with `git diff --cached` before committing to ensure the commit scope is accurate and contains no unintended files, debug code, or secrets.
- Write concise, accurate commit messages describing what changed and why. Follow the repository's `conventional-commits` skill or local commit conventions when applicable.

## 3. Local Verification

Before submitting changes to the main branch:

1. Run the relevant local tests, linters, type checks, or build checks for the modified areas.
2. Confirm that local tests pass and resolve any failures on the feature branch with atomic follow-up commits (or clean fixups before pushing).
3. Verify the working tree and commit list:
   ```bash
   git status
   git log <default-branch>..HEAD --oneline
   ```

## 4. Open a Pull Request via GitHub CLI (`gh`)

When local verification is complete and the branch needs to be submitted to the main branch:

1. Verify that `gh` is installed and authenticated:
   ```bash
   command -v gh
   gh auth status
   ```
2. Draft the PR details locally and present them to the user for review before creating the PR. Include:
   - Target base branch and head branch
   - PR title
   - Full PR description (summary of changes, local test/verification results, and any notable impacts such as schema changes)
3. Wait for explicit user confirmation. Do **not** run `gh pr create` until the user approves the PR title and description; apply any requested edits first.
4. After the user confirms, push the feature branch to the remote repository (if not already pushed) and create the pull request targeting the default branch using `gh`:
   ```bash
   git push -u origin <current-branch>
   gh pr create --base <default-branch> --title "<pr-title>" --body "<pr-body>"
   ```
5. Verify that the command succeeded and share the PR URL with the user.

## 5. Missing `gh` or Failure Handling

- **Never auto-install `gh`**: If GitHub CLI (`gh`) is not installed in the local environment, do **not** attempt to install it automatically (e.g., via `brew`, `apt`, `winget`, or download scripts) unless the user explicitly asks you to install it.
- **Report failures clearly**: If `gh` is unavailable, not authenticated, or if `git push` / `gh pr create` fails for any reason (network/sandbox restrictions, permissions, remote conflicts, etc.):
  1. Stop the PR submission step instead of trying workarounds.
  2. Inform the user of the exact reason and error output.
  3. Report the current branch name, commit summary, and whether the branch has been pushed to the remote.
  4. State the manual next steps the user can take (e.g., installing/authenticating `gh`, pushing the branch, or opening the PR in GitHub).
