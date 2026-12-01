---
"tt-project": patch
---

The GLM guard closes three gaps and lets one more read pass. A function or alias named for a command the guard reads (`grep`, `sed`, `cat`, `ls`, `python`) is refused, because it turns the next call into code the guard never read. An ANSI-C quote that ends a string at an escaped quote (`$'\''`) is refused, because the guard's quote reader and the shell disagree about where the string ends. A quoted `sed` script or `grep` pattern is blanked only after the real command word, not after the word inside a string. A `sed` script with a `w` command counts as a write without `-i` too. A script a `cat > "$TMPDIR/f" <<'EOF'` heredoc wrote may run with a `$(pwd)` argument when nothing could replace `pwd`. The GLM prompt says to name the run folder and the worktree by literal paths.
