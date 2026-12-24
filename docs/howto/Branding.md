# Your own look: logo, colours and font

DocuElevate can appear under your own name, with your logo, your colours and your font. The operator sets the look of
the whole installation. The admins of a Tribe can give their Tribe a look of its own on top of it; other Tribes do not
notice. Both work in the classic and in the new interface, in light and dark mode, and in the mails.

## Where to set it

| Who | Where | Applies to |
|---|---|---|
| Operator | **Administration → Logo and colours** (`/admin/branding`) | Everyone, also the sign-in page |
| Operator, for a Tribe | **Administration → Tribes → Logo and colours** | The members of that Tribe |
| Tribe admin | **Manage Tribe → Logo and colours** | The members of that Tribe |

The preview next to the form shows light and dark while you type. Nothing changes for others until you save.

## What you can set

| Field | Notes |
|---|---|
| Name | Replaces "DocuElevate" in the header, texts, page titles and mails. At most 40 characters. |
| Logo, logo for dark mode | PNG, JPEG or WebP, up to 2 MB. Without a dark one, the normal logo stands on white in dark mode. |
| Icon | Small square picture for the browser tab. |
| Main colour | Buttons and links. All other shades are derived from it. |
| Tint of the greys | Optional. Empty means that the greys follow the main colour. |
| Font | One of the built-in fonts, the font of the device, or your own WOFF2 file up to 1 MB. |
| Corners | Square, slightly rounded or round. |
| Footer text, support link | A web address or a mail address. |

A main colour that is too light for white text (contrast below 4.5:1) is refused, and the form offers the nearest colour
that works. Red, green and yellow for messages stay the same in every look. SVG files are not accepted, because they
can contain scripts; export the logo as PNG.

## What a Tribe takes over

Every field a Tribe leaves empty comes from the operator's look. Two things belong together: a Tribe with its own name
or logo does not show the operator's pictures, and a Tribe with its own main colour does not get the operator's tint.

Somebody who belongs to several Tribes sees the look of the Tribe chosen in the header, and the operator's look for "All
Tribes".

While an own colour, font or corner style is set, the design under **Account → Profile** cannot be chosen. Light and dark
can.

## People who are not signed in

Visitors see the operator's look. The operator can allow **Show it to people who are not signed in**. Then a Tribe's look
also appears

- on its own sign-in address, for example `https://docs.example.com/t/acme`,
- in invitations and mails to people who are not members yet,
- on pages behind shared links.

This is off by default: a stranger could otherwise dress up a page as another company. Switch it on if you know the
Tribes on your installation.

## What stays

- The links to the licence and the attributions, and the pages about the DocuElevate project itself.
- The iPhone app and the browser extension keep the DocuElevate look.
- The setting `UI_THEME` still decides the look where no own colours are set.

## For developers

- `app/utils/branding.py` decides whose look a page gets and builds its CSS variables. `app/utils/brand_colors.py`
  derives the shades. `app/utils/product_name.py` replaces the name in texts, so translations keep "DocuElevate".
- Tables `branding` and `branding_files`. The files are served from `/branding/{id}` on the same origin, under a random
  id that changes with every upload.
- API: `/api/admin/branding` and `/api/tribes/{tribe_id}/branding` (`GET`, `PUT`, `POST …/preview`,
  `POST` and `DELETE …/files/{logo|logo_dark|icon|font}`).
- Templates use `brand` (`brand.name`, `brand.logo_url`, `brand.themed`) and the filter `brand_title`.
  Use CSS variables instead of fixed colours, and `calc(8px * var(--round, 1))` for corners in the new interface.
