# Exported histories

The same completed run as the Server exports it. An SDK that reads exported histories must accept
each of these files, and must refuse a copy in which one value has changed.

| File | From | Form |
| --- | --- | --- |
| [`server-3.76.0-bundle.json`](server-3.76.0-bundle.json) | the published Server 3.76.0 | `GET …/history/export` |
| [`server-3.76.0-portable.json`](server-3.76.0-portable.json) | the published Server 3.76.0 | `GET …/history/export?schema=durable-workflow.portable.history-export&schema_version=1` |
| [`server-3.77.0-bundle.json`](server-3.77.0-bundle.json) | a build of Server 3.77.0 | as the first one |
| [`server-3.77.0-portable.json`](server-3.77.0-portable.json) | a build of Server 3.77.0 | as the second one |

## The run

The workflow `shared.echo` on the task queue `shared-echo` has one argument and returns it. It has no
steps, so every SDK can replay it. The argument, and the entry `order` in the memo, is

```json
{"empty_map": {}, "empty_list": [], "numbered": {"0": "a", "1": "b"}, "text": "λ/é", "number": 1.0}
```

## What the checksum covers

`integrity.checksum` is the SHA-256 of the file without `integrity`, written as follows:

- The keys of each object are sorted by their UTF-8 bytes. Lists keep their order.
- There are no spaces and line breaks. A slash stays as it is.
- Characters outside ASCII are written as `\uXXXX`.
- A float keeps its fraction: `1.0`, not `1`.

**Servers 3.0 to 3.76.0** compute the checksum over another form of the file: there, an empty object is
`[]`, and an object with the keys `"0"`, `"1"` and so on is a list. The file itself shows the objects. So
an SDK tries the file as it is first, then this form. A signature covers the same form as the checksum.

`python3 -m unittest tests.test_exported_histories` checks the files against these rules.

## Keep it up to date

When a release of the Server changes what an export looks like, add its two files here and copy them to
the SDKs. Remove a file once its Server is older than the previous release.
