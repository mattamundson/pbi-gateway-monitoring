# Fork and update

This engineering pass started from upstream commit `b03d4d1707b6819b7e4ce82a9fd3e9eee012f81d`. Record the actual upstream SHA at the time of your fork. Preserve LICENSE and NOTICE. Keep environment-specific values outside version control.

On a clean working tree in your fork, add the remote once. Check `git remote -v` first. Review changes on a dedicated branch.

```sh
git remote add upstream https://github.com/mattamundson/pbi-gateway-monitoring.git
git fetch upstream main
git switch -c review/upstream-sync
git log --oneline HEAD..upstream/main
git diff --stat HEAD...upstream/main
git merge --no-commit --no-ff upstream/main
python scripts/run_local_checks.py
```

Resolve conflicts before validation. Abort an uncommitted merge with `git merge --abort` if review fails. Run the [full checks](docs/OFFLINE-ACCEPTANCE.md) before merging a reviewed update into your fork. Compare any local schema or policy changes explicitly. For first data start with the [local demo](README.md#run-locally). For an approved pilot, follow the [evidence guide](docs/PILOT-GUIDE-START-HERE.md).
