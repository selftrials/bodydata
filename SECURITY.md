# Security

## Reporting a problem

Please report a vulnerability privately, through GitHub: open the **Security** tab of this repository and choose
**Report a vulnerability**. Only the maintainers see the report. Don't open a public issue or pull request for it.

Say what you found, how to reproduce it, and what someone could do with it. A crafted file is welcome as an
attachment to the private report.

We aim to reply within a week, and to agree a date with you before anything is disclosed. We credit reporters who
want to be named.

## What counts

The importers read files people download from device makers and other apps, the reader opens downloaded records
and fetches them with a person's token, and the formula language reads text people type. So in particular:

- a crafted export that runs code, reads or writes outside its folder, or exhausts memory or disk when imported
  (XML entities, zip paths and sizes, FIT records, CSV mappings);
- a crafted record zip that does any of that when `bodydata.open` reads it;
- the reader sending a token anywhere but the site it was given, or following a redirect with it; an adapter that
  sends data anywhere but the address its caller named (the Nightscout one sends readings to a site you name);
- a formula that escapes the parser, runs as code, or reads another person's days;
- a way for a score or an export to reveal more about a person than its inputs, such as a sensitive type;
- anything in this repository that shouldn't be public: a key, a token or a real person's data.

A problem in the selftrials site itself can be reported the same way. A problem in a device maker's own app or API
belongs with that maker.

## Supported versions

Only `main` is supported. Fixes land in selftrials' own repository and reach `main` here with the next sync.
