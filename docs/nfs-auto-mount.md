# NFS auto-mount

The NFS storage plugin mounts the configured share **automatically** — there is
no need to run `mount` by hand. When you configure an NFS destination in the
WebUI (server, export path, local mount point) and click **Test Connection**, the
backend mounts the share, verifies writability, and leaves it mounted so the
folder browser can navigate it.

## Why mounts need root

Mounting requires root privileges. The backend therefore uses a small helper,
`/usr/local/libexec/hyperdeck-nfs-mount`, and calls it with `sudo` whenever it is
not already running as root.

The helper refuses anything other than an NFS share mounted directly under
`/mnt`, such as `/mnt/hyperdeck_nfs`. It always adds `nosuid,nodev,noexec`, and
only accepts common NFS mount options. To use a folder anywhere else, mount the
share yourself, for example in `/etc/fstab`. The plugin uses a share that is
already mounted as it is.

The Linux NFS userspace helper is also required. On Raspberry Pi OS / Debian,
install it with `sudo apt install nfs-common`; `mount.nfs` is provided by that
package. The repository updater installs `nfs-common` automatically when it is
missing on Debian-based systems.

### Option A — keep the service as a limited user (recommended)

`update.sh` installs the helper. Then allow the service account to run it:

```bash
sudo install -D -o root -g root -m 0755 scripts/hyperdeck-nfs-mount /usr/local/libexec/hyperdeck-nfs-mount
sudo install -m 0440 deploy/hyperdeck-tools.sudoers /etc/sudoers.d/hyperdeck-tools
sudo visudo -c
```

The shipped file assumes the service runs as `sj-tech`; edit the username to
match your `hyperdeck-tools.service` `User=`.

Earlier versions of this file allowed `mount` and `umount` directly, which let
the service account take over the machine. `update.sh` replaces that rule in
`/etc/sudoers.d/hyperdeck-tools`. If you put it in another file, remove it there.

### Option B — run the service as root

Set `User=root` in `hyperdeck-tools.service`. The helper must still be
installed, but no sudoers rule is required, at
the cost of running the whole process as root.

## Browsing NFS shares

The destination folder browser in the WebUI can navigate the mounted share
directly. The mount point (e.g. `/mnt/hyperdeck_nfs`) appears under the
`/mnt` quick-access entry, and the browser will auto-mount the share on demand
if it is not already up.

If **Test Connection** reports a permission error after a successful mount, the
problem is on the NFS *server* side — typically `root_squash` mapping the
client's root to `nobody`. Fix the export (e.g. `no_root_squash` on a trusted
LAN, or `all_squash,anonuid=<uid>,anongid=<gid>` matching the client user) and
re-test.
