# New interface

DocuElevate has two web interfaces: the **classic** one and a **new** one that is being built page by page. Both use
the same addresses, the same API and the same data. A page that has no new version yet opens in the classic interface.

## Turn it on

`UI_INTERFACE_MODE` (or **Admin > Settings > UI**) decides for the whole instance:

| Value | Effect |
|---|---|
| `off` | Classic interface only. This is the default. |
| `optional` | Classic by default. Every account can switch under **Account > Profile > Interface**. |
| `default_new` | New by default. Every account can switch back in the same place. |

## Ways back

From the smallest to the largest:

1. **One page:** add `?ui=classic` to the address. Only this one request uses the classic interface.
2. **Your account:** Account > Profile > Interface > *Classic interface*.
3. **This browser, even when the new interface does not load:** open `/classic`. It needs no script and no database, and
   keeps this browser in the classic interface for 30 days. The account's own choice stays as it is. `/classic?off=1`
   ends it early, and so does choosing an interface in the profile.
4. **Automatic:** if a new page cannot be rendered, the server shows the classic page instead and logs one error
   (sent to Sentry when it is set up). If a new page does not start in the browser within 8 seconds, it shows
   "Something is stuck here" with a button to the classic interface. Without JavaScript the same button appears.
5. **The whole instance:** set `UI_INTERFACE_MODE=off`. In the environment this value always wins over the one saved in
   the settings, so it also works when the settings page cannot be reached. Restart the API after changing the
   environment.

## For developers

- The new version of `frontend/templates/<name>.html` is `frontend/templates/next/<name>.html`. It gets the same context.
  `app/views/base.py` picks it; the choice itself is made in `app/utils/ui_interface.py`.
- Every new page includes `next/_rescue.html` in its `<head>` and `next/_rescue_panel.html` as the first element of its
  `<body>`, and calls `window.uiReady()` once its script has started.
