# Contacts

[← Back to the documentation index](../index.md)

You can access your iCloud contacts/address book through the `contacts`
property:

```pycon
>>> for c in api.contacts.all or []:
...     print(c.get("firstName"), c.get("phones"))
John [{'field': '+1 555-55-5555-5', 'label': 'MOBILE'}]
```

Note: These contacts do not include contacts federated from e.g.
Facebook, only the ones stored in iCloud.

## MeCard

You can access the user's info (contact information) using the `me` property:

```pycon
>>> api.contacts.me
Tim Cook
```

And get the user's profile picture (returns `None` if the card has no photo):

```pycon
>>> api.contacts.me.photo
{'signature': 'the signature', 'url': 'URL to the picture', 'crop': {'x': 0, 'width': 640, 'y': 110, 'height': 640}}
```

## Contacts CLI

```bash
icloud contacts list --username you@example.com
icloud contacts list --username you@example.com --format json
icloud contacts me --username you@example.com
```

In both table and `--format json` output, `icloud contacts list` reads Apple's
`emailAddresses` field (falling back to `emails`) and formats labelled phone and
email entries as `value (LABEL)` (for example, `+1 555-55-5555-5 (MOBILE)` or
`jane@icloud.com (HOME)`). Unlabelled entries render as the plain value.
