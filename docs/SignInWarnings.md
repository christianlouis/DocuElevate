# Sign-in warnings

DocuElevate can warn at once when a sign-in looks unusual or when somebody changes what protects the instance.
Every warning says what happened, when, how (sign-in method and device), where (network, country and address) and why
it was sent.

## Switch it on

Set `SECURITY_ALERTS_ENABLED=true`, or switch it on under **Administration → Settings → Notifications**.
The operator gets the warnings over `NOTIFICATION_URLS`, so set at least one address there.

Every browser has to become known once. Expect one warning for each of your devices at its next sign-in.
Afterwards they stay quiet.

## What you are warned about

| Event | Warning | Who hears it |
|---|---|---|
| Sign-in from a browser that never signed in to this account before | always, except the very first sign-in of a new account | the person; the operator too for administrators |
| Sign-in from a country that is new for the account | always, also from a known device | the same |
| Sign-in with the built-in administrator (`ADMIN_USERNAME`) | always | the operator |
| Five sign-ins to one account within 10 minutes | once an hour | the same as for a sign-in |
| Failed sign-ins to one account (`SECURITY_ALERT_FAILED_LOGINS`) or 20 on the whole instance within 15 minutes | once an hour | the person, the operator |
| New administrator, or an account that somebody signed in created | always | the operator |
| Changed security setting: addresses of services, passwords and keys, sign-in, backup destination, the warnings themselves | always | the operator |
| Database backup downloaded or restored, database copied | always | the operator |
| List of backups opened with a device that has been known for less than a week | once a day for each address | the operator |

A new network alone is no reason, because phones change networks all day. It is named when there is another reason.
Events that belong together come as one message, at most four an hour for the same kind and account.

A person hears it in DocuElevate and on the phone, or by mail without the iPhone app. Quiet hours do not hold
back a warning. Whoever switches off the warnings or changes `NOTIFICATION_URLS` triggers a last message over the
addresses that were set before.

The one-time password of `docuelevate emergency-login` has its own notice and is not covered here. Access with an API
token and changes made directly in the environment or in the database are not seen.

## See all sign-ins

**Account → Sign-ins and warnings** lists the last 50 sign-ins of the account. Administrators also see unusual events of
other accounts. If something there was not you, sign out all devices in your profile and change your password.
Signing out everywhere also forgets all other known browsers, so an intruder who comes back is reported again.

## What is stored

- A random cookie `known_device` (400 days). The server keeps only its hash.
- Sign-ins with time, method, browser, address, network and country. They are deleted after 180 days.
- Failed sign-ins without the name that was typed, unless an account with that name exists.

Sign-ins are also recorded while the warnings are off, so that known devices exist when you switch them on.

Network and country come from the public-domain list of [iptoasn.com](https://iptoasn.com). The whole list is downloaded
to `WORKDIR/netinfo` every two weeks while the warnings are on (the first time in the following night at 05:10) and
searched there, so no address of a user is sent anywhere. Without it you still get warnings, only without network and
country. The country is the one the network operator is registered in.

## Requirements

- The reverse proxy must set `X-Forwarded-For` itself and discard a value sent by the client. Otherwise somebody can
  make up the address in the warning.
- A worker for the queue `upload_maintenance` and Celery beat must run. New events are checked every 15 seconds.
