# The myCKW portal API (unofficial)

CKW does not document any of this and can change it without notice. Values
are described by shape only; no account data is recorded here.

Every statement below carries a mark that says how it was established:

- **[B]** observed on 2026-11-22 by watching what the portal at
  `https://my.ckw.ch` does in a logged-in browser.
- **[P]** read from the login page itself on 2026-11-22 and again on
  2026-11-23, each time fetched once without signing in (a plain GET of the authorization URL with a throw-away PKCE
  challenge). Nothing was submitted.
- **[T]** read on 2026-11-23 from the login theme's public JavaScript
  (Keycloakify theme `dtp-theme`; the files the login page links under
  `/resources/<build id>/login/dtp-theme/dist/assets/`: `index-*.js`,
  `KcPage-*.js`, `Login-*.js`). Fetched without signing in; nothing was
  submitted. This shows what the theme's pages render and post. It does not
  show which page the server sends to a given account, nor what the server
  does with a request. The files are not kept in this repository.
- **[R]** reported by another developer, not verified here.
- **[A]** an assumption, based on how Keycloak normally behaves. Not
  observed.

## Login

- **[B]** Keycloak, realm `https://id.ckw.ch/realms/CKW-prod`
  (discovery: `/.well-known/openid-configuration`), public client `dtp-web`,
  authorization-code flow with PKCE (S256), scope `openid email profile`.
- **[B]** `redirect_uri=https://my.ckw.ch/` is accepted by the authorization
  endpoint.
- **[P]** The authorization URL answers 200 with the login page directly (no
  redirect in between) and sets the cookies `AUTH_SESSION_ID`,
  `KC_AUTH_SESSION_HASH` and `KC_RESTART` (path below the realm), which tie
  the following requests to this login attempt. The host is served through
  Cloudflare, which adds a bot-management cookie (`__cf_bm`); a scripted
  client may therefore be challenged or refused.
- **[P]** The login page is a Keycloakify single-page app. The HTML has no
  `<form>` and no `<input>`; the body is an empty `<div id="root">`. It
  carries a JavaScript object literal `const kcContext = {...}` that is not
  JSON: it contains functions, comments and trailing commas, and `/` is
  written as `\/` in most strings.
- **[P]** Where the page says which step it is:
  `kcContext.pageId = "login.ftl";` is assigned after the literal;
  inside the literal there are `"templateName": "login.ftl"` and
  `"pageId": "login"` (without `.ftl`).
- **[P]** The form target is `kcContext.url.loginAction`, an absolute URL:
  `https://id.ckw.ch/realms/CKW-prod/login-actions/authenticate?session_code=…&execution=…&client_id=dtp-web&tab_id=…&client_data=…`.
- **[P]** The page has no `message` object when there is no error. Field
  errors are delivered as code: `kcContext.messagesPerField.get` is a
  function of the form
  `function (fieldName) { … if(fieldName === 'username' || fieldName === 'password' ){ return ''; } … if(fieldName === 'totp'){ return ''; } … }`,
  with the error text in place of the empty string. Message texts are HTML
  encoded (the page ships a `decodeHtmlEntities` helper).
- **[P]** The client's description in the page reads "Public client for the
  myCKW customer web portal (login and SMS MFA with dtp-theme)", and the
  password step runs a custom authenticator
  (`auth-username-password-form-custom`). So a second step by SMS exists and
  is rendered by the same theme.
- **[P]** The page also offers Google and Apple sign-in
  (`/broker/<alias>/login`). Out of scope here.
- **[T]** Pages of the theme. It has components of its own for
  `login.ftl`, `register.ftl`, `login-reset-password.ftl`, `info.ftl`,
  `error.ftl`, `login-update-password.ftl`, `login-verify-email.ftl`,
  `terms.ftl`, `login-update-profile.ftl`, `delete-account-confirm.ftl`,
  `login-page-expired.ftl`, `login-idp-link-confirm.ftl`,
  `login-idp-link-email.ftl`, `login-oauth-grant.ftl`,
  `idp-review-user-profile.ftl` and three pages that Keycloak does not have:
  **`login-sms.ftl`** (asks for the SMS code), **`phone-number-form.ftl`**
  (asks for a mobile number) and **`login-reset-phone-number.ftl`**. Every
  other page id falls through to Keycloakify's stock pages, among them
  `login-otp.ftl`, `login-username.ftl`, `login-password.ftl`, `code.ftl`,
  `select-authenticator.ftl`, `login-config-totp.ftl`, `login-reset-otp.ftl`,
  `login-recovery-authn-code-input.ftl`, `delete-credential.ftl` and the
  WebAuthn pages.
- **[T]** `login.ftl` is one form with user name and password together (not
  username-first), posted to `kcContext.url.loginAction`:
  - `username` (text; left out when `kcContext.usernameHidden` is set, which
    is Keycloak's re-authentication case),
  - `password` (only when `realm.password`; **[P]** it is `true`),
  - `credentialId` (hidden, value `kcContext.auth.selectedCredential`;
    **[P]** the login page has no such value, so it is posted empty),
  - `rememberMe` (checkbox, only when `realm.rememberMe`; **[P]** it is
    `false`, so the field does not exist).

  The submit button has no name. The theme can also render the stock
  `login-username.ftl` and `login-password.ftl`, but **[P]** the server sent
  `login.ftl` for `dtp-web`.
- **[T]** Errors on `login.ftl`: the theme shows `kcContext.message.summary`
  as the only text, when `messagesPerField.existsError("username",
  "password", "global")` holds or a `message` exists. It never shows the
  per-field text, and it never looks at `message.type`. So a rejected
  password is expected to come with a `message` object (not observed).
- **[A]** A wrong password is answered with the login page again
  (`login.ftl`), now with the error.
- **[T]** `login-sms.ftl`, the second step. One form,
  `id="kc-sms-code-login-form"`, posted to `kcContext.url.loginAction`:
  - **`code`**: a hidden `<input type="tel" name="code">` holding the six
    digits typed into six separate boxes (the boxes have no names; the
    button stays disabled below six characters; pasting accepts digits
    only),
  - `login`: the name of the submit button, which has no value (a browser
    sends it as an empty field).

  There is no `credentialId` and no other hidden field. The page's
  `kcContext` also has `hiddenPhone` (the mobile number; the theme itself
  replaces all but the last four characters with `*` before showing it, so
  the page source may hold more of the number than the screen shows: never
  log or keep the page).
- **[T]** No action is needed to have the SMS sent: the page says "You have
  received an SMS" as soon as it is shown. "Send new code" is not a form
  field or an endpoint: it calls `window.location.reload()`, that is, it
  requests the current page again. "Change phone number" is a link to
  `kcContext.url.loginResetCredentialsUrl + "&location=login-sms"`.
- **[T]** Errors on `login-sms.ftl`: `kcContext.message.summary`, shown as
  an error text; `message.type` is not looked at.
- **[T]** `phone-number-form.ftl` posts `phoneNumber` (and the button
  `phonenumber`) to `loginAction`; shown as an application-initiated action
  it also has a `cancel-aia` button. Its titles are those of step 2 of the
  registration and of "change mobile number". An account without a mobile
  number would presumably get it after the password (not observed).
- Still not known (the theme cannot show it): whether the server sends
  `login-sms.ftl` to every account of `dtp-web`, what it answers to a wrong
  or an expired code (same page with a `message`, presumably), how many
  attempts it allows, whether showing the page again sends another SMS, and
  whether fields other than `code` in the request are ignored.
- **[A]** On success Keycloak answers 302 to `redirect_uri` with `code` and
  `state` in the query. The code is exchanged at
  `/protocol/openid-connect/token` (`grant_type=authorization_code`,
  `client_id`, `code`, `redirect_uri`, `code_verifier`; no client secret).

### What the integration does with this

`portal_login.PortalLogin` performs the steps above over plain HTTP with a
cookie jar of its own and never follows the final redirect to my.ckw.ch.
Every request goes through the shared limiter. The credentials are posted
as `username`, `password` and an empty `credentialId`, which is what the
theme's form posts **[T]**. The SMS step
(`portal_parse.is_code_page`, `portal_parse.sms_code_form`) follows the
theme as well:

- Only `login-sms.ftl` and Keycloak's own `login-otp.ftl` count as the code
  step, and only with a `loginAction`. Every other page that follows the
  password (`phone-number-form.ftl` for an account without a mobile number,
  `login-reset-phone-number.ftl`, update password, verify e-mail, terms,
  `code.ftl`, the WebAuthn pages, …) ends the login with a message that names
  the page: it asks for something the integration cannot answer, and the
  user has to finish that step at my.ckw.ch first.
- The code is posted to `loginAction`: for `login-sms.ftl` as `code` plus
  the empty button field `login`, exactly what the browser sends **[T]**;
  for `login-otp.ftl` as `otp`.
- If CKW shows the same page again, its message is shown to the user and the
  code can be entered again. The page name and the field names are logged at
  debug level; values and page bodies never are.
- There is no "send new code". The browser's equivalent is requesting the
  page again; the integration's is starting the sign-in again.
- The login requests bypass the middlewares of Home Assistant's HTTP
  session. One of them resolves the target of every redirect answer, also
  of one that is not followed, and refuses loopback addresses; on a network
  whose DNS answers `my.ckw.ch` that way the login would fail after the SMS
  code was used. As it is, the final redirect causes neither a DNS lookup
  of `my.ckw.ch` nor a request to it.

Still open: what the server really answers at this step has not been
observed (see "Still not known" above).

## Tokens

- **[B]** Access token: JWT (RS256), lifetime 300 s, `azp: dtp-web`,
  `aud: account`.
- **[B]** Refresh token: JWT (HS512). Its expiry was about 30.4 days after
  the login time and did not move after a refresh, so the session has an
  absolute cap and needs a new interactive login about once a month.
- **[R]** Refresh tokens rotate (each refresh returns a new one and the old
  one stops working). The integration treats that as true: it stores the new
  refresh token before using anything else from the answer, and never sends
  two refreshes at once.
- **[A]** Refresh is the standard `grant_type=refresh_token` with
  `client_id=dtp-web` and no secret; a dead refresh token is answered with
  400 `invalid_grant`. The integration starts a new sign-in on 400 or 401
  and treats every other failure as temporary.
- The integration does not store the `id_token` (it holds name and e-mail
  address and is not needed). That holds for both sign-in methods.

### What the integration does with this

- A refresh request and the storing of its answer run as one unit that an
  entry reload or a stop of Home Assistant does not interrupt: once CKW has
  answered, the rotated refresh token is saved even if nobody waits for it
  any more, and an unload waits (up to 30 s) for an answer that is on its
  way.
- After every refresh the new end of the session (`refresh_expires_in`) is
  compared with the previous one. If time has passed and the end has not
  moved, the session has an absolute end; that matches the **[B]**
  observation above. The integration then sends no keep-alive refreshes
  (they could not extend anything) and only looks, shortly after the end
  and without a request, to start the new sign-in. Access tokens are still
  refreshed whenever a data request needs one.
- A refresh token that was answered with 400 or 401 is not sent again; later
  attempts fail locally until the user has signed in.

## Data API

Everything in this section is **[B]** unless marked otherwise.

Base `https://dtp-apim.azure-api.net`. Every call sends
`Authorization: Bearer <access token>` and `Accept: application/json`.
All responses are wrapped:
`{"status": {"type": "SUCCESS" | "ERROR", "code", "message", "textId", "context"}, "body": …}`.

| Call | Notes |
|---|---|
| `GET /account-api/api/v1/account` | Works without `x-ckw-gpnr`. `body.accounts[]`: `gpnr` (7-digit customer number as string), `name`, `address{streetAddress, postalCode, city}`, `mainAccount`. |
| `GET /account-api/api/v2/account/contracts?market=regulated` | Needs header `x-ckw-gpnr: <gpnr>` (400 without it; 400 for an unknown `market`). `body.activeContracts[]` and `body.expiredContracts[]`: `contractId`, `meterId` (33-character metering point), `supplyStartDate`, `supplyEndDate`, `contractDescription`, `deliveryType`, `product`, `premiseId`, `contractAccountId`, `tariffType`, `energyProduct`, `gridProduct`, `id`, `label`, `secondaryLabel`, `locationId` (numeric string), `energyTrackerAvailable`, `locationWithMultipleContracts`, `activeMeterGroupType` (e.g. `BASIC`), `selectionScope`, `isFeedIn`, `isProduction`. |
| `POST /measurement-api/api/v1/electricityconsumption/measurements/location` | Needs `x-ckw-gpnr` (403 without it) and `Content-Type: application/json`. Body: `{"aggregation", "startDate": "YYYY-MM-DD", "endDate": "YYYY-MM-DD", "locationId", "activeMeterGroupType"}`. |

Measurement details:

- `aggregation`: `FIFTEEN_MINUTES`, `HOUR` and `DAY` return 200.
  `QUARTER_HOUR`, `MINUTE`, `NONE` return 400. An unknown `locationId`
  returns 500.
- `startDate` and `endDate` are both inclusive calendar days: one day of
  `FIFTEEN_MINUTES` returns 96 rows, `00:00` to `23:45`.
- Ranges that worked in one request: 63 days of `FIFTEEN_MINUTES` (6,048
  rows), 365 days of `HOUR` (8,760 rows), about three years of `DAY`.
- `body`: `type` (`consumption`), `sumEnergy`, `averageConsumption`,
  `amountTotalEnergy`, `amountTotalSum`, flags (`maxPowerAvailable`,
  `isMultiContractLocation`, `reactivePowerAvailable`,
  `dynamicTariffAvailable`, `amountAvailable`, `energyForecastAvailable`,
  `forecastAvailable`), `maxPowerPerMonth[] {timestamp, maxPower, amount}`,
  `measurements[]`.
- `measurements[]`: `timestampStartOfPeriod` (`"2026-11-21T00:00"`, no
  offset; it follows the calendar day, so it is local time, Europe/Zurich),
  `energy` (kWh as a numeric string), `amount.total` (CHF as a string; at
  `HOUR` there is also `amount.energy`), and at `HOUR` also `maxPower` (kW).
- Data ends with yesterday. A request for today returns 200 with an empty
  `measurements` list.
- Not observed: how the two hours around the daylight-saving switches are
  reported (a 23-hour and a 25-hour day), and any rate limit.

The portal also calls
`POST /measurement-api/api/v2/electricityconsumption/comparison/location`
(comparison figures; not needed) and offers a download; another developer
documents `POST /measurement-api/api/v1/file/location` (CSV) and
`/file/excel/location` (XLSX), not verified here.

### What the integration does with this

- Discovery: one account request, then one contract request per `gpnr`.
  Each **active** contract becomes a delivery point (`meterId`); `isFeedIn`
  makes it a return meter, `isProduction` a production meter, anything else
  consumption. `gpnr`, `locationId` and `activeMeterGroupType` are kept with
  the delivery point. The account's identity is the `gpnr` of the main
  account. Expired contracts and other markets are ignored.
- **[A]** Several contracts of the same kind at one location
  (`locationWithMultipleContracts`, `isMultiContractLocation`): never
  observed. The measurement request names a location and a meter group, not
  a contract, and its answer is one series, so the contracts cannot be told
  apart in the data. Discovery keeps the first such contract as the
  location's delivery point, leaves the others out and logs a warning (a
  count, no identifiers). Whether the series is the sum over the contracts
  is unknown.
- Measurements: `FIFTEEN_MINUTES`, one request per location, whole calendar
  days. The answer's `type` decides which delivery point of that location
  gets the rows. **[A]** Only `consumption` was observed; how feed-in or
  production values are delivered is unknown, so such delivery points stay
  empty unless an answer names their kind (`feedIn`/`return`/`production`
  are guesses).
- Timestamps are converted from Europe/Zurich to UTC in the order received.
  **[A]** On the 25-hour day the first occurrence of a repeated local time
  is taken as summer time and the second as winter time; on the 23-hour day
  a time in the missing hour is dropped. A row whose `energy` is missing or
  unreadable still counts as an occurrence and is dropped afterwards.
- **[A]** `amount` can be missing on a row (the body has an
  `amountAvailable` flag; rows without an amount were not observed). The
  cost of an hour is imported only when all four of its rows carry an
  amount.
- An answer with `status.type` other than `SUCCESS` is an error even with
  HTTP 200. 401 leads to one token refresh and one repeat; 403 stops all
  requests for hours.
