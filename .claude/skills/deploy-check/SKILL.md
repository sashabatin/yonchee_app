---
name: deploy-check
description: Follow a deploy of the Yonchee bot after a push to dev or after the owner merged a pull request into main, and confirm that the new revision is the one answering. Use right after `git push` to dev and when the owner says a pull request is merged.
allowed-tools:
  - Bash(gh run list *)
  - Bash(gh run view *)
  - Bash(gh run watch *)
  - Bash(az containerapp revision list *)
  - Bash(az containerapp show *)
  - Bash(az containerapp logs show *)
  - Bash(python tools/prod_stats.py *)
---

# Did the deploy land

A green workflow only says the commands ran. The bot is deployed when the new revision
is healthy, takes the traffic and has logged its start line.

1. The run: `gh run list --limit 3`, then `gh run watch <id> --exit-status`.
   A failed `test` job stops everything before the image is built. A failed
   `Check that the bot loads inside the image` step means a missing package. A failed
   `Check that the image can be pulled without a password` step means the package in
   GitHub's registry is not public; the bot is untouched and stays on its revision.
2. The revision (`<env>` is `dev` or `prod`):
   `az containerapp revision list -n yonchee-bot-<env> -g younchee-bot-rg --query "[].{name:name,traffic:properties.trafficWeight,health:properties.healthState,image:properties.template.containers[0].image}" -o table`
   The newest revision (`run-<run number>-<attempt>`, or the same with `-scale` after a
   change of the cooldown) must be Healthy with traffic 100, and its image must start
   with `ghcr.io/`.
3. The start line: `python tools/prod_stats.py logs --env <env> --tail 300 --grep "is up"`
   and look for `Bot @... is up (env=<env>)`. This command masks tokens and ids itself.
   Do not read the log with `az containerapp logs` (the project settings deny it) and do
   not write a mask by hand: that is how a bot token got into a chat on 2026-12-30.
4. Scale settings travel with the deploy:
   `az containerapp show -n yonchee-bot-<env> -g younchee-bot-rg --query properties.template.scale`
   (prod: cooldown 3600, dev: 300, one replica at most).
5. A real request: the skill `telegram-e2e` (short set on dev; two pages on prod).
6. Numbers: `python tools/prod_stats.py errors --env <env> --days 1`,
   `engine --env <env> --days 1`, and `starts --env <env> --days 1` for the image size
   and the pull time of the new image. `errors` shows only errors (severity 3 and up);
   a failed or slow call to the store is a warning:
   `python tools/prod_stats.py logs --env <env> --grep "read ahead|get_user failed|upsert failed"`.

Report what was checked and what was not. If the run is green but the revision is not
healthy, say so first: the previous revision is still the one answering.

Going back: every revision made by this workflow points at its own image tag
(`dev-<run>`, `prod-<run>`), so activating an older revision brings back the older code.
That holds for revisions whose image starts with `ghcr.io/`. Older ones (prod up to
run 104) point at the Azure registry, which is no longer used and gets deleted; such a
revision cannot start once it is gone. The same code is in GitHub's registry under the
same tag from `prod-101` on, so going back to it means a new revision from that image:
`az containerapp update -n yonchee-bot-prod -g younchee-bot-rg --image ghcr.io/<owner>/yonchee-bot:prod-<run> --revision-suffix back-<run>`
(a change to prod: the owner agrees to the exact command first).
Revisions from before 2026-12-30 point at the moving tags `:dev` and `:prod`, which are
no longer pushed.

Going back past the release that brought `/interface` leaves its menus behind: they live
at Telegram, and older code overwrites only the default menu and the admins' chats. People
would still see `/interface`, and an unknown command gets silence. The step is
`delete_my_commands` for each of the 8 language codes (`en ru uk es de fr pl pt`); it
changes the prod bot, so the owner agrees first. Chats of people who chose a language keep
their own menu until it is deleted for that chat.
A chat menu deleted by hand leaves `menu_sig` in the person's row saying that it is
there, and after going forward again it is never restored: clear `menu_sig` in those rows
(the same field tells which chats have a menu of their own).
