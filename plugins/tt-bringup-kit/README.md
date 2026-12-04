# TT bring-up kit

A Claude Code plugin that brings a Hugging Face model up on a Tenstorrent QB2 (four Blackhole chips): served
tokens/s per user and time to first token near the hardware's floors, accurate against fp32, served through vLLM and
evaluated against the model card.

- `prompt.md` and `run_spec.json`: the brief and the run spec (defaults; agreed with you per run).
- `skills/`: what the session loads when it needs it (speed, accuracy, serving, evals, device jobs, ttnn traps).
- `launcher/`: prepares a host and starts an unattended run (steps in `launcher/README.md`).

**Quick start:** on the QB2 host, open Claude Code in this folder and ask it to bring up a model, e.g. "Bring up
Qwen3.8-Flash-Next." It finds the model's max context and the card's scores, drafts the run spec
(`run_spec.json`), revises it with you, and shows the full setup; the run starts when you confirm. You may need a
Hugging Face login on the host. The run uses the same Claude login as your session and is unattended until its
budget ends (48 h by default); your session relays a line per hour.

If `claude` is not found, start it as `~/.local/bin/claude` (or `export PATH=$HOME/.local/bin:$PATH`); if it is not
installed, use the official installer (https://claude.com/claude-code), not pip.
