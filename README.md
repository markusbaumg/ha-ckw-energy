# CKW Energy for Home Assistant

A custom integration that imports a household's electricity consumption and
cost from the Swiss utility [CKW](https://www.ckw.ch) into Home Assistant's
long-term statistics, so they can be used in the Energy dashboard.

- Hourly energy (kWh) and cost (CHF) per metering point, built from CKW's
  15-minute values.
- History is loaded gradually after setup (two years by default), newest
  first.
- Every request to CKW is deliberately slow and randomly spaced. See
  [Throttling](#throttling).

> **Not affiliated with CKW.** This is a private project, not made,
> endorsed or supported by CKW AG. It uses CKW's systems the way a customer's
> browser does; CKW may change them at any time. Use at your own risk.

> **Status.** Method B (myCKW portal login) has been running on the author's
> own Home Assistant since 27 November 2026: sign-in, account lookup and the
> import work against the real CKW systems. Method A (OpenEnergy) is
> implemented and tested against mocked CKW answers, but has not been run
> against CKW yet. See [Limits and risks](#limits-and-risks) before relying
> on it.
>
> What is known about the portal comes from the sources that
> [docs/portal-api.md](docs/portal-api.md) names for each statement (the
> website in a logged-in browser, CKW's public login page and its theme
> files).

## What you get

The data is written as *external statistics*. They are not entities; you
find them in the Energy dashboard's pickers and under
**Developer tools → Statistics**.

| Statistic id | Unit | Meaning |
|---|---|---|
| `ckw_energy:<slug>_energy_consumption` | kWh | Energy taken from the grid |
| `ckw_energy:<slug>_energy_return` | kWh | Energy fed into the grid |
| `ckw_energy:<slug>_energy_production` | kWh | Energy produced |
| `ckw_energy:<slug>_energy_cost` | CHF | Cost (or compensation) for that metering point |

`<slug>` is the last six characters of the metering point number (one
character more for each time two metering points would otherwise get the
same slug). The full number is stored in the config entry only and does not
appear in statistic ids, entity ids, logs or diagnostics.

Sensors (none of them is meant for the Energy dashboard):

| Sensor | Per | Notes |
|---|---|---|
| Last imported measurement | metering point | diagnostic, timestamp |
| Energy of last complete day | metering point | kWh; attribute `day` says which day |
| Login session expires | account | diagnostic, timestamp; unknown if CKW does not report it |
| Requests paused until | account | diagnostic, timestamp; unknown while requests are allowed. Attributes: `reason` (`forbidden`, `failures`, `quota`, `backoff`) and `last_update` (outcome of the last daily update) |

The sensors stay available when CKW cannot be reached, because what was
imported before is still true. *Requests paused until* is the place to look
when nothing new arrives: it shows when the integration has stopped asking
CKW (for example after a 403) and until when.

## The two sign-in methods

The setup dialog starts with a menu. Both methods feed the same import, so
the statistics look the same whichever you use. Set up **one** of them per
household: the integration refuses a second entry for a metering point that
is already imported.

| | A: OpenEnergy | B: myCKW portal login |
|---|---|---|
| What it is | CKW's official API for customers | The API behind the my.ckw.ch website |
| Supported by CKW | Yes | No. Unofficial; it can change, break or be blocked at any time |
| What you need | A client ID that CKW issues on request | Your myCKW e-mail, password and the SMS code |
| Sign-in | In your browser, on CKW's own login page | Typed into Home Assistant |
| Signing in again | When CKW ends the session (lifetime unknown) | About every 30 days, with password and a new SMS code |
| What is stored | Client ID, optional secret, access and refresh token | E-mail address, access and refresh token. **Never the password** |
| Cost values | Base price without VAT and surcharges | The portal's `amount.total` (not checked against an invoice) |
| Feed-in and production | Yes, if CKW lists such meters | Consumption only, as far as known (see [Limits and risks](#limits-and-risks)) |
| Verified against CKW | No | No; the SMS step follows CKW's login theme, not an observed login |

Use **A** if CKW gives you a client ID. It is the supported way, your
password never passes through Home Assistant, and nothing has to be typed in
every month. **B** is for people who cannot get a client ID and accept that
it is unofficial: CKW can change or block it at any time, and using an
undocumented API with a scripted login may not be what CKW's terms of use
allow. Sign-in with Google or Apple is not supported by method B.

**Switching from one method to the other.** Remove the old entry, then add
the new one. The statistics are kept and the new entry continues the same
statistic ids, so energy is not counted twice: values that are fetched
again replace the stored ones. The **cost** statistic, however, then mixes
two definitions (see the table): the new method rewrites the cost of the
days it loads (the history depth, newest first) and everything older keeps
the old method's values, so cost totals step up or down at that date. If
that matters, delete `ckw_energy:<slug>_energy_cost` under **Developer
tools → Statistics** before adding the new entry; it is rebuilt as far back
as the history depth reaches.

## Installation on Home Assistant OS

Requires Home Assistant 2026.11 or newer.

**With the Marketplace**

Home Assistant 2026.11 has the Marketplace built in; it replaces HACS, which
is no longer loaded (`/hacs` leads to the Marketplace).

1. Open the Marketplace and add
   `https://github.com/markusbaumg/ha-ckw-energy` as a custom repository of
   type *Integration*. The Marketplace asks you to connect it to GitHub
   first; custom repositories need that connection.
2. Install *CKW Energy* and restart Home Assistant.

Where exactly the Marketplace puts "custom repositories" in its menus has
not been checked for this README, and installing this way has not been
tried yet.

**By hand**

Copy the folder `custom_components/ckw_energy` into
`/config/custom_components/` on your instance (for example with the *Samba
share* or *Terminal & SSH* add-on) and restart Home Assistant.

**From a checkout of this repository**

```sh
bin/deploy                          # copies to root@homeassistant.local
HA_HOST=root@192.0.2.10 bin/deploy  # another host
```

`bin/deploy` needs the *Terminal & SSH* add-on. It replaces
`/homeassistant/custom_components/ckw_energy` wholesale, does not restart
Home Assistant, and prints the restart command.

## Setup

### Method A: OpenEnergy

1. Ask CKW for access to the OpenEnergy API. You receive a **client ID**
   (and possibly a client secret). Tell CKW that the client needs this
   redirect URI:

   ```
   https://my.home-assistant.io/redirect/oauth
   ```

2. In Home Assistant: **Settings → Devices & services → Add integration →
   CKW Energy → OpenEnergy**.
3. Enter the client ID. Leave the secret empty if CKW gave you a public
   client without one.
4. Your browser opens CKW's login page. Sign in there. The page then sends
   you through *My Home Assistant* back to your instance; confirm the
   prompt. (My Home Assistant must know your instance's address. It asks
   for it the first time.)
5. The integration reads your account once and lists your electricity
   meters. The entry is created.

Nothing else happens right away. The first data request is sent 30 to 120
seconds later, and history follows in small steps over the next days.

Technical details: authorization-code flow with PKCE (S256) against
`https://id.ckw.ch/realms/CKW-prod`, scope `openid`, no `response_mode`
parameter. The client ID, the optional secret and the access and refresh
token are stored in the config entry (`.storage/core.config_entries`), like
for every OAuth integration. The `id_token` CKW sends along (it holds name
and e-mail address) is not needed and not stored, with either method.

### Method B: myCKW portal login

1. In Home Assistant: **Settings → Devices & services → Add integration →
   CKW Energy → myCKW portal login**.
2. Enter the e-mail address and password of your myCKW account and submit.
   Home Assistant now opens CKW's login page and sends the credentials, with
   a pause of 2 to 6 seconds before each step, so the dialog takes a moment.
3. CKW sends a code by SMS. Enter it in the second form. (An account without
   a second step skips this form.)
4. The integration exchanges the login for tokens, reads your customer
   account(s) and their active contracts once, and creates the entry.

If reading the account fails for a passing reason (a timeout, a server
error) after the sign-in has worked, the dialog keeps the fresh tokens and
shows a form that repeats only that lookup, up to three attempts in all. You
do not have to sign in again, and CKW does not have to send another SMS. The
same holds for method A.

What happens with what you type:

- The **password** and the **SMS code** are sent to CKW's login server
  (`id.ckw.ch`) and nowhere else. They are not stored, not logged and not
  kept in memory after the dialog closes.
- The **e-mail address** is stored in the config entry, so the next sign-in
  can show which account it is for.
- The **tokens** are stored in the config entry. CKW replaces the refresh
  token at every refresh; the new one is saved immediately.

If CKW rejects the password or the code, the form shows CKW's own message
and you can try again. A 403 or a 429 from CKW ends the dialog: wait before
trying again.

**The SMS step is not verified against CKW's server.** How CKW's page asks
for the code was read from the public files of its login theme, without
signing in: the page is called `login-sms` and posts the code in a field
named `code`. The integration answers exactly that page that way (and
Keycloak's standard `login-otp` page with `otp`). What CKW's server does
with the answer has never been observed.

Any other page after the password ends the sign-in with a message that
names the page. That is the case, for example, when CKW first wants a
mobile number, a new password or a confirmation: finish that step in a
browser at my.ckw.ch, then start the sign-in again.

If your first login stops at the code step:

- The form shows the name of CKW's page in brackets, for example
  `CKW [login-sms]`. Please report that name.
- For more detail, set the log level of `custom_components.ckw_energy` to
  `debug` and repeat. Before the first entry exists the integration has no
  menu to do that, so run the action `logger.set_level` under **Developer
  tools → Actions** with the data `custom_components.ckw_energy: debug`.
  Later on, **Settings → Devices & services → CKW Energy → ⋮ → Enable debug
  logging** does the same. The log then contains page names and field
  names, never the values typed in.

The technical side is described in [docs/portal-api.md](docs/portal-api.md).

### Signing in again

When CKW ends the login session, Home Assistant shows its usual
*Reconfigure / sign in again* prompt for the entry. Statistics, slugs and
options are kept. Signing in with a different CKW account is refused.

If you close the prompt, or the sign-in ends with an error, the prompt comes
back with the next daily update (once a day). While the session is ended
these daily checks send nothing to CKW, also after a restart of Home
Assistant or a change of options. Days that were missed while the prompt
was waiting are fetched after the sign-in (see [Throttling](#throttling),
*Missed days*).

The prompt also appears when CKW's data API answers 401 to an access token
that was issued a moment before. From then on nothing is sent for this
entry until you have signed in again; a restart of Home Assistant tries
once more.

- **Method A:** confirm the client ID and sign in in the browser as before.
- **Method B:** CKW ends the session about 30 days after the login, however
  often it was refreshed in between. The prompt asks for the password, then
  for a new SMS code. The *Login session expires* sensor shows the date in
  advance, so you can build your own reminder on it.

## Adding the statistics to the Energy dashboard

**Settings → Dashboards → Energy**

- *Electricity grid → Add consumption*: choose `CKW <slug> consumption`.
  For the cost choose *Use an entity tracking the total costs* and pick
  `CKW <slug> cost`.
- *Return to grid* (if you feed in): choose `CKW <slug> return`, and
  `CKW <slug> compensation` for the money received.
- *Solar panels* (if CKW meters your production): `CKW <slug> production`.

It can take until the first data request has run before the statistics
show up in the pickers.

To remove imported data, delete the statistics under
**Developer tools → Statistics**. Removing the integration keeps them.

## Throttling

All requests to CKW go through one limiter that is shared by all entries of
the integration and remembers its state across restarts. For both methods
that covers data requests, token refreshes and the account lookup during
setup; for method B also every step of the login (login page, password, SMS
code, token exchange) and for method A the exchange of the authorization
code when the browser comes back from CKW.

- **Pause between requests.** A random 5 to 20 seconds (uniform) between
  any two requests. Requests never overlap. While you wait in the setup
  dialog the pause is 2 to 6 seconds after the last request that was sent,
  there is a single attempt per request, and neither the daily cap, an open
  circuit breaker nor a background request that is sitting out a backoff
  holds it up.
- **Daily cap.** At most 40 data requests in any 24 hours. Retries count;
  logins and token refreshes do not. The count is on the careful side: a
  request that got no answer (a timeout, a dropped connection) counts,
  because it may have reached CKW. Only an attempt for which no connection
  to CKW could be made at all is not counted. Method A needs one request per fetch.
  Method B needs one per location (address), so a household with two
  locations uses the budget twice as fast. The history import leaves
  untouched what the daily update and its one retry need on two days in a
  row, because any 24 hours can hold yesterday's pair and today's: 4
  fetches (4 requests with method A, 4 per location with method B). If the
  cap is too low for that plus one history request, a warning is logged and
  history loads only when the whole budget is free.
- **Backoff.** On 429, 5xx, 408, timeouts and connection errors: up to 3
  attempts, waiting 60 s, then 120 s, each with up to 50 % random extra,
  never more than 30 minutes. If CKW names a wait (`x-ratelimit-reset`,
  `Retry-After`), the longer of the two counts. A wait above 15 minutes is
  not sat out: all requests stop until then. During a backoff no other
  background request is sent.
- **Circuit breaker.** Any 403 stops all background requests for 12 to 18
  hours. Four failed requests in a row stop them for 6 to 9 hours. Data
  requests are also counted by themselves, so four failed data requests in
  a row have the same effect even when the token refreshes between them
  succeed. A quota header saying that nothing is left stops them until the
  reset.
- **Daily update.** Once a day at a random time between 05:00 and 09:00
  (Home Assistant's time zone), chosen anew every day. It sends a single
  fetch, for the newest days of the re-import window: all 7 with the
  defaults. If the window is longer than one request may cover, the older
  part is fetched by the history timer, at its pace. If yesterday's data is
  not there yet, there is one retry at a random time 2 to 8 hours later.
- **History.** One request of 7 days per wake-up, with a random 4 to 12
  minutes between wake-ups, newest first. Progress is saved after every
  step and continues after a restart. It ends at the configured depth, at
  the start of your supply, or after 21 days in a row without any data. A
  change of *History to import* applies to an import that is already
  running: less history (or 0) ends it there, more history extends it. A
  date range that CKW refuses outright (an error instead of an empty
  answer) while the daily update works is asked for again about once a day
  and given up after the third refusal; for the history that counts as its
  end. The same holds for older days of the re-import window that are
  fetched by this timer.
- **Missed days.** If the last successful daily update is longer ago than
  the re-import window (Home Assistant was off, CKW was down, a sign-in was
  left waiting), the days in between are fetched by the same timer and at
  the same pace as the history, before the history continues. This reaches
  back 90 days, or as far as the history depth if that is more.
- **Days CKW publishes late.** The integration remembers up to which day
  CKW has delivered data. Days after that which have dropped out of the
  re-import window are asked for again by the same timer: at once when
  newer data shows up, otherwise after 1, 2, 4 and then every 8 days, up to
  90 days back. "Delivered" is judged for the account as a whole, by the
  meter with the newest data: one meter that lags behind the others for
  longer than the re-import window is not noticed.
- **Session keep-alive.** The login session is refreshed after a random 50
  to 80 % of its remaining lifetime as reported by CKW, at least every 12
  hours and never more often than every 10 minutes; if CKW reports no
  lifetime, every 45 to 75 minutes. The rate therefore follows what CKW
  reports: a session that lasts 30 minutes unless it is refreshed costs 60
  to 96 token requests a day, evenly spaced; a session of a day or more
  costs about two. The most it can ever be is 144 a day: a session that
  lasts less than 10 minutes is not kept alive, it ends and you are asked
  to sign in again. Each refresh
  shows whether it moved the end of the session. If it did not (method B:
  the session ends about 30 days after the login whatever happens), there
  is no keep-alive at all, because it could not extend anything; the data
  requests still refresh the short-lived access token when they need it.
  Shortly after such a session has ended, the prompt to sign in appears
  without a request being sent. A refresh token that CKW has rejected is
  not sent again, also not after a restart.
- **Starting Home Assistant sends nothing.** A missed daily update runs 1
  to 5 minutes after the start.

Under normal conditions that is one data request a day (per location with
method B), plus the history import during the first days (two years take
about three days). Method B's access tokens live five minutes, so each of
these requests is preceded by one token refresh. Only the integration's
own timers send requests: asking Home Assistant to update one of the
sensors (`homeassistant.update_entity`) sends nothing.

### Options

**Settings → Devices & services → CKW Energy → Configure.** The form does
not accept values outside the limits, and the stored values are forced
back into them when read.

| Option | Default | Allowed |
|---|---|---|
| Shortest pause between two requests | 5 s | 3 to 60 s |
| Longest pause between two requests | 20 s | 6 to 120 s, at least 3 s above the shortest |
| Data requests per 24 hours | 40 | 4 to 100 |
| History to import | 730 days | 0 to 1830 days |
| Shortest gap between history requests | 4 min | 2 to 240 min |
| Longest gap between history requests | 12 min | 4 to 480 min, at least 2 min above the shortest |
| Recent days to re-import every day | 7 | 1 to 30 |
| Days per request | 7 | 1 to 31 (halved automatically if CKW says the answer is too big) |
| Daily update window | 05:00 to 09:00 | at least one hour, start before end |

With several entries, the limiter uses the longest pauses and the lowest
cap of all of them.

## How the import works

- 15-minute values are summed into hours. Only complete hours (all four
  quarters present) are imported. The cost of an hour is imported only when
  all four quarters carry a cost; an hour that CKW has priced only in part
  is left out of the cost statistic until a later re-import finds it
  complete.
- Each statistic has a running sum, as the Energy dashboard expects. Every
  import reads the stored sum just before its window and rebuilds the sums
  from there. Importing the same days again changes nothing; a value CKW
  corrected later moves all later sums by exactly the correction; older
  history can be inserted in front of newer data.
- OpenEnergy timestamps are UTC. The portal reports local time
  (Europe/Zurich) without an offset, which is converted to UTC
  (`logic.localize_naive`). Two days a year need a rule:
  - On the 25-hour day in autumn the local hour 02:00 to 02:59 happens
    twice. The rows are read in the order CKW sends them: the first time a
    repeated local time appears it is taken as summer time (the earlier
    instant), the second time as winter time. If CKW sends that hour only
    once, it lands on the earlier instant and the later hour stays empty,
    which makes it an incomplete hour that is not imported. A row without a
    usable energy value still counts as an appearance, so it cannot shift
    the second pass into the first.
  - On the 23-hour day in spring 02:00 to 02:59 does not exist. A row with
    such a time is dropped.

  How the portal really reports these two days has not been observed.

## Limits and risks

- **The data is a day late.** CKW publishes values up to yesterday, and not
  always early in the morning. There are no live readings.
- **Cost is not the invoice.** OpenEnergy reports CKW's base price without
  VAT and surcharges, so the dashboard shows less than the invoice. The
  portal reports an `amount.total` per interval; what it includes has not
  been compared with an invoice.
- **Not yet verified against the real systems.** Open points for method A:
  whether the end date of a request is included and whether CKW cuts days
  in UTC or in Swiss time (the integration judges by where the data of a
  history answer ends, adapts, and corrects a first impression of
  "included" if a later answer contradicts it; until then yesterday may
  arrive with the retry or a day later. With a history depth of 0 there are
  no history answers to learn from), how many days one request may cover (it
  halves the range when CKW says "too big"), CKW's quota, and how long a
  login session lasts. Open points for method B: what CKW's server answers
  at the SMS step (see above), the two daylight-saving days, and any rate
  limit.
- **You have to sign in again** whenever CKW ends the session; with method
  B that is about once a month. Until you do, nothing is imported. The gap
  is filled afterwards, up to 90 days back (or the history depth, if that
  is more).
- **Method B is unofficial and may break or be blocked.** It relies on an
  undocumented API and on the structure of CKW's login page, both of which
  CKW can change without notice. CKW's login sits behind a bot protection
  service; a scripted login may be challenged or refused at any time, and
  repeated attempts could draw attention to the account. If CKW answers
  403, the integration stops all requests for 12 to 18 hours and does not
  try to get around it.
- **Method B imports consumption only, as far as known.** The portal's
  measurement request names a location, and the only answer ever observed
  was of type `consumption`. Contracts marked as feed-in or production are
  listed, but they stay empty unless the portal's answer names their kind.
  Only active contracts of the regulated market are read. Two contracts of
  the same kind at one location (for example a separate heat-pump contract)
  are imported as **one** delivery point, under the first contract's
  metering point: the portal answers per location with a single series, and
  whether that series is the sum of the contracts has not been observed. A
  warning in the log says when this happens.
- **Secrets on disk.** Tokens (and for method A the client ID and secret,
  for method B the e-mail address) are in Home Assistant's config entry
  storage, unencrypted like all integration credentials. The diagnostics
  download redacts them, together with customer, location and metering
  point numbers. The myCKW password is never written anywhere.

## Development

```sh
uv sync --locked --group dev # creates .venv with Home Assistant and the test tools
uv run pytest                # test suite
uv run ruff check .          # lint
uv run ruff format --check . # formatting
```

- Python 3.14.2 or newer. The integration has no PyPI requirements;
  `pyproject.toml` holds development tooling only, and `uv.lock` pins it
  (after changing a dependency run `uv lock` and commit the result).
- Tests use `pytest-homeassistant-custom-component` 0.13.375, which pins
  Home Assistant 2026.10.4. No release for 2026.11 existed when this was
  written. Raise the pin when one is published.
- The same suite runs on Home Assistant 2026.11, the version the
  integration is made for, when `tests/ha_newer.py` is loaded before the
  test plugin (the file says why):

  ```sh
  uv venv .venv-ha2026.11
  echo "homeassistant==2026.11.3" > .venv-ha2026.11/overrides.txt
  uv pip install -p .venv-ha2026.11 --group dev --override .venv-ha2026.11/overrides.txt
  .venv-ha2026.11/bin/python -m pytest -p tests.ha_newer
  ```
- Traffic simulations (`tests/test_traffic_*.py`) run Home Assistant on a
  simulated clock against a fake CKW that counts every request.
  `CKW_TRAFFIC_REPORT=1 uv run pytest tests/test_traffic_lifecycle.py
  tests/test_traffic_scenarios.py` prints requests per 24 hours and the
  shortest gap for every scenario.
- CI (`.github/workflows/ci.yaml`) runs ruff, pytest on both Home Assistant
  versions and hassfest. It needs no secrets and never contacts CKW.
- Layout: modules without Home Assistant imports hold the logic (`model`,
  `logic`, `schedule`, `limiter`, `auth`, `settings`, `backend`, `errors`;
  for method A `openenergy_parse` and `openenergy`; for method B
  `portal_parse`, `portal_login` and `portal`). `coordinator`, `statistics`,
  `sensor`, `config_flow`, `oauth`, `throttle` and `diagnostics` connect
  them to Home Assistant.
- The two methods meet at `backend.CkwBackend`; `async_create_backend` in
  `__init__.py` is the only place that chooses between them. Everything
  after the backend is shared.
- Method B's login is a small state machine (`portal_login.PortalLogin`).
  What it knows about the SMS page (from CKW's login theme, not from an
  observed login) is confined to two functions in `portal_parse.py`:
  `is_code_page` and `sms_code_form`. The
  login tests run against a fake Keycloak on localhost
  (`tests/portal_fakes.py`) whose login page has the shape of CKW's real
  one.
- API references: CKW's official OpenEnergy specification (a RAML file
  that CKW hands out; it is not included here) and
  [docs/portal-api.md](docs/portal-api.md) (observations).

Tests and documents contain made-up identifiers only. Do not commit
captured traffic, tokens or real customer and metering point numbers.

## Licence

MIT, see [LICENSE](LICENSE).
