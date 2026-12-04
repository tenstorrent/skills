# TT bring-up kit

A Claude Code plugin that brings a Hugging Face model up on a Tenstorrent QB2 (four Blackhole chips): served
tokens/s per user and time to first token near the hardware's floors, accurate against fp32, served through vLLM and
evaluated against the model card.

- `prompt.md` and `run_spec.json`: the brief and the run spec (defaults; agreed with you per run).
- `skills/`: what the run loads when it needs it (speed, accuracy, serving, evals, device jobs, ttnn traps).
- `launcher/`: prepares a host and starts an unattended run (details in `launcher/README.md`).

## Start a bring-up
1. **On the QB2 host**, get the kit into a folder of its own:
   ```
   git clone --depth 1 --branch mvasiljevic/bringup-kit-v3.3 https://github.com/tenstorrent/skills.git /tmp/skills
   cp -r /tmp/skills/plugins/tt-bringup-kit ~/bringup-kit-v3.3
   ```
2. **Open Claude Code in that folder** (`cd ~/bringup-kit-v3.3 && claude`) and ask it to bring up a model, e.g.
   "Bring up Qwen/Qwen4-35B-A3B." It follows `launcher/README.md`: finds the model's max context and the card's
   scores, checks the host, drafts the run spec with you, shows the full setup, and starts the run when you confirm.
3. **Leave it.** The run is unattended until its budget ends (48 h by default). Your session tells you where the
   hourly progress line is (follow it with `tail -f`), deals with anything that needs attention, and gives you a
   summary at the end.

Nothing to install: the launcher loads the plugin into the run (`--plugin-dir`). Needed on the host: Claude Code
logged in (the run uses your session's login), a Hugging Face login (`hf auth login`; accept the GPQA dataset's terms
on its page), tmux, jq, git, Docker for SWE-style evals, and user lingering (`sudo loginctl enable-linger $USER`) so
the run outlives your logout. Each run gets its own work folder, so its Claude memory and history start empty; a new
kit folder per kit version does the same for your session.

If `claude` is not found, start it as `~/.local/bin/claude` (or `export PATH=$HOME/.local/bin:$PATH`); if it is not
installed, use the official installer (https://claude.com/claude-code), not pip.
