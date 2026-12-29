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
   `Check that the bot loads inside the image` step means a missing package.
2. The revision (`<env>` is `dev` or `prod`):
   `az containerapp revision list -n yonchee-bot-<env> -g younchee-bot-rg --query "[].{name:name,traffic:properties.trafficWeight,health:properties.healthState,image:properties.template.containers[0].image}" -o table`
   The newest `run-<number>` must be Healthy with traffic 100.
3. The start line: `az containerapp logs show -n yonchee-bot-<env> -g younchee-bot-rg --tail 80 --format text`
   and look for `Bot @... is up (env=<env>)`. Mask the bot token if you quote log lines:
   the Telegram library logs request URLs.
4. Scale settings travel with the deploy:
   `az containerapp show -n yonchee-bot-<env> -g younchee-bot-rg --query properties.template.scale`
   (prod: cooldown 3600, dev: 300, one replica at most).
5. A real request: the skill `telegram-e2e` (short set on dev; two pages on prod).
6. Numbers: `python tools/prod_stats.py errors --env <env> --days 1`,
   `engine --env <env> --days 1`, and `starts --env <env> --days 1` for the image size
   and the pull time of the new image.

Report what was checked and what was not. If the run is green but the revision is not
healthy, say so first: the previous revision is still the one answering.
