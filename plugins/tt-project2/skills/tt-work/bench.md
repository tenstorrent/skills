# Benchmarks: models, quality and speed

A benchmark is worth its cost only when its result can be trusted. One valid run settles a question;
ten doubtful runs settle nothing. Read this before you measure a model, a pipeline or a speed-up.

## Budget

- Benchmarks get at most a tenth of the day's spend. Start the stream with `--kind bench`; the daemon
  holds it when that share is used.
- One thorough, valid set per model. Then stop. Run again only when the model, its settings, the
  harness or the case set changed.
- Never spend more on measuring a model than the model's work is worth this week.

## A valid case set

| Rule | Why |
|---|---|
| At least 10 cases, better 20 to 30, of the kind of work the result will route | Fewer says nothing; a 1-case difference at 10 cases is noise |
| Cases come from real delivered work (a merged change with the test that proves it), or from a public set with reference solutions | Invented cases measure the inventor |
| **The origin check.** For cases taken from a model's own past work, run that same model first, in the same harness. It must pass at least 80% | If the model that did the work cannot redo it, the cases or the grader are broken. Fix them before any comparison |
| **The reference check.** For a public set, the reference solutions must pass at least 95% under your grader | Same reason |
| Grade with a command that passes or fails (the case's own test), not with a model's opinion | Opinions drift and flatter |
| Every arm gets the same harness, tools, time limit, repository state and instructions | Otherwise you measure the set-up |
| Each model runs at its maker's recommended settings and its best effort level; write them down | A model at wrong settings is a broken base case |

Record each arm, the origin model first:

    ttp2 bench record --class code --engine claude --model opus --effort high --pass 11 --n 12 \
        --set replay-2026-12 --origin claude:opus
    ttp2 bench record --class code --engine tt --model zai-org/GLM-5.3 --effort max --pass 10 --n 12 \
        --set replay-2026-12 --origin claude:opus
    ttp2 bench record --class code --engine tt --model <m> --pass 27 --n 30 --set <public-set> \
        --origin public --reference-pass 0.97

Never benchmark a hosted model listed as reserved in `ttp2 route`: it is kept for other people's
work, and ttp2 refuses it. `ttp2 bench record` says whether the row is valid and why. Only valid rows route work
(`ttp2 route`): the cheapest model within 10% of the best pass rate on the set gets the class.
Tenstorrent-hosted models cost nothing per token, so they win every tie they are valid for.

## Quality and speed of a model pipeline (video, image, sound, text)

1. **Start from a base case that is known to be good.** Run the reference implementation at its
   recommended settings (steps, resolution, frame count, scheduler, adapter and weights version) and
   check that its output is right: look at the frames, listen to the sound, read the text. If the
   base case looks wrong, stop and fix that. A comparison against a broken base is worthless.
2. **Compare like with like.** Same prompts, same seeds, same resolution, steps and length in every
   arm. Use several seeds; one seed can flatter or damn any change.
3. **Quality gates speed.** A faster setting counts only if it passes the same quality checks as the
   base. Report a setting that fails them as failing, with what is wrong, never as a speed-up.
4. **Measure on a warm, whole machine.** Full device set (for a galaxy: all 32 chips), model loaded,
   first run thrown away. Never while another user's job runs there.
5. **Split the time.** Report end-to-end and on-device time separately, and each stage (text encode,
   denoise steps, decode) when the question is where the time goes. Give the spread over runs, not
   one number.
6. **Look before you show.** Open the outputs yourself before a result goes to the user. A metric
   that excludes what the eye sees first (for example a flicker score that ignores motion) must say so.

## Report

One table: arm, settings, n, passes or the measured values with spread, cost, time. Mark every
invalid row and why. Say what you did not measure.
