# Versions

The firmware and the server ship separately (an OTA update, a deploy), so each has its own semantic version, taken from
git tags: `fw-v1.2.0` and `server-v1.2.0`. There's no version number in a file to bump. `tools/version.sh fw` and
`tools/version.sh server` print the current ones:

| Version | Meaning |
| - | - |
| `1.2.0` | The component's code is what the tag has |
| `1.2.0-dev.3.g4a91625` | 3 commits to it after the `1.2.0` tag, the last one `4a91625` |
| `1.2.0-dev.3.g4a91625.dirty` | The same, plus uncommitted changes |
| `1.2.0-dev.3.d1220150606` | Firmware bench build (`--dev` or `--define`), unique by its time (`MMDDHHMMSS`) |
| `0.0.0-dev...` | No tag in this history yet |
| `unknown` | Not built or deployed by the scripts (e.g. the server run from a checkout) |

- Only commits to the component's own code count: `src/departure-board/` for the firmware; `busboard/`, `deploy/`,
  `pyproject.toml` and `uv.lock` in `server/`. A server or docs commit doesn't change the firmware's version.
- `-dev` builds come *after* the version they name. Strict semver sorts them before it, but nothing here sorts
  versions: the boards and the server only check whether two are equal.
- Firmware versions are at most 31 characters (the board's OTA record). `tools/version.sh` refuses longer ones.
- Builds from before this scheme report a git hash, and old telemetry keeps those. That includes firmware `1.0.0`, which
  was tagged afterwards: it's `31b1a9f`, and a board running it says so. Server `1.0.0` (`b8d223a`) reports no version.

The two versions don't have to match. What ties them together is the sync protocol, which has its own version (`v` in the
sync request and response).

## Which number to bump

| | Firmware | Server |
| - | - | - |
| Major | Needs something besides the OTA: a USB flash, new hardware, a server deploy first | Needs a change on the host or in the config, or drops support for firmware that's still deployed |
| Minor | New or changed behaviour | New or changed behaviour |
| Patch | Fixes only | Fixes only |

## Releasing

Tag a commit, preferably on `main`: a tag only counts for commits that have it in their history, so a squash or rebase
merge would leave it behind.

**Firmware**

```sh
git tag -a fw-v1.1.0 -m "Firmware 1.1.0"
git push origin fw-v1.1.0
tools/release-firmware.sh 002 busboard@<vps>     # once per board, then set fw and ota_until (docs/ota.md)
```

Then make the GitHub Release: Releases > Draft a new release > choose the `fw-v1.1.0` tag, title "Firmware 1.1.0", and
notes on what changed for the boards. Don't attach the `.bin`: it contains the board's token and the WiFi passwords.

**Server** (a tag, no GitHub Release)

```sh
git tag -a server-v1.1.0 -m "Server 1.1.0"
git push origin server-v1.1.0
BUSBOARD_CONFIG=server/config.vps.toml server/deploy/deploy.sh busboard@<vps>
```

The dashboard's header and `version` in `/health` show what's running. Don't move or reuse a tag: a board that already
runs (or rolled back) a version never downloads that version again.
