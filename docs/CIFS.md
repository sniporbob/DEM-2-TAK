# CIFS/NAS storage and recovery

Use this workflow when source TIFFs or the output SQLite will not fit on the
Ubuntu machine's local drive. The converter writes the output directly to
the mounted destination; it does not stage a second full SQLite locally.

## Mount the actual share

A GUI/file-manager connection often appears as
`/run/user/.../gvfs/smb-share:server=...`. Ordinary file writes there may work
while SQLite writes or locks fail. A `:` in a PROJ grid path is also a Linux
search-path delimiter. Use a kernel CIFS mount and keep grids in the default
local user cache.

```bash
sudo apt update
sudo apt install cifs-utils
sudo mkdir -p /mnt/atak
sudo mount -t cifs "//nas.example/TAK" /mnt/atak -o "username=YOUR_NAS_USER,uid=$(id -u),gid=$(id -g),vers=3.1.1,cache=strict"
findmnt -T /mnt/atak
```

Replace the server, share and username with yours. The example requests SMB
3.1.1; use a compatible SMB3 version if your server requires a different one.
With no password option it prompts for the password. NAS permissions still
control whether that account can write. The uid/gid settings map local
ownership where the server does not provide it.

`findmnt` should identify the expected share and `cifs` filesystem. If it
instead shows the machine's root filesystem, the share is not mounted:
writing under that directory would consume local storage. Check the mount
again after a reboot before starting a long conversion.

If the shell changes to a `>` prompt after entering the command, it is
waiting for an unfinished quote or continuation. Press Ctrl+C and re-enter
the command with paired quotes. The mount has not started yet.

## Check SQLite behavior on the destination

Run as the same ordinary user that will run the converter:

```bash
python check_output.py /mnt/atak/output --verbose
```

The probe creates a temporary child directory, verifies commit/rollback and
reopening, checks that a second process is excluded while a writer holds a
lock, and checks that a later writer can proceed after release. It removes
its probe files. Merely creating a text file with `touch` cannot test these
behaviors.

If the default protocol reports `database is locked`, test SQLite's built-in
directory-based Unix lock protocol:

```bash
python check_output.py /mnt/atak/output --sqlite-vfs unix-dotfile --verbose
```

Proceed only with a protocol that passes on your actual mount. Then use
the **same VFS** on conversion, resume and update:

```bash
python dem_to_atak.py /mnt/atak/DEM /mnt/atak/output/Terrain.sqlite --sqlite-vfs unix-dotfile --download-grids
python dem_to_atak.py /mnt/atak/DEM /mnt/atak/output/Terrain.sqlite --sqlite-vfs unix-dotfile --resume
```

`unix-dotfile` creates an adjacent `Terrain.sqlite.lock` directory for locks.
It retains rollback journals and synchronization; it does not disable
locking. Default-lock and dotfile-lock connections cannot see each other's
locks. Keep database browsers, other converters and other machines' live
connections closed while converting. After every connection closes, the
finished SQLite is an ordinary file; ATAK needs no special VFS setting.

The probe establishes basic functionality. It cannot certify power-loss,
disconnect or server-cache durability. Leave SQLite's journaling and locking
enabled. Allow room beside the output for its rollback journal and any backup.

## Optional credentials file / persistent mount

This keeps passwords out of shell history and the shared `/etc/fstab` file.
Use an editor to fill the file with your real values; do not commit it:

```bash
mkdir -p "$HOME/.config/atak-terrain"
umask 077
nano "$HOME/.config/atak-terrain/smb.credentials"
chmod 600 "$HOME/.config/atak-terrain/smb.credentials"
```

Contents:

```ini
username=YOUR_NAS_USER
password=YOUR_NAS_PASSWORD
```

Add `domain=YOUR_DOMAIN` only if needed. Mount with:

```bash
sudo mount -t cifs "//nas.example/TAK" /mnt/atak -o "credentials=$HOME/.config/atak-terrain/smb.credentials,uid=$(id -u),gid=$(id -g),vers=3.1.1,cache=strict"
```

For an optional `/etc/fstab` entry, use your **absolute** credentials path and
actual numeric UID/GID (check `id -u` and `id -g`). This is a template, not a
command to paste unchanged:

```fstab
//nas.example/TAK /mnt/atak cifs credentials=/home/YOUR_USER/.config/atak-terrain/smb.credentials,uid=1000,gid=1000,vers=3.1.1,cache=strict,_netdev,nofail 0 0
```

Test the entry with `sudo mount /mnt/atak`, then verify `findmnt -T /mnt/atak`.
For paths containing spaces, consult the fstab/mount documentation for the
appropriate escaping. `nofail` allows boot to continue if the NAS is absent;
it does not make an absent share usable. Unmount with `sudo umount /mnt/atak`
only after all work using it has stopped.

## Recover after an interrupted process

A normal Ctrl+C rolls back uncommitted writes and closes the database. Wait
for the prompt; worker shutdown can take time. Resume from the saved
checkpoint using the same source paths, Python environment, grids and VFS.

A killed process/VM crash can leave an empty `.lock` directory. Before
removing it, confirm **all** connections to that SQLite are closed on **all**
machines. Then remove only the exact empty lock directory:

```bash
rmdir /mnt/atak/output/Terrain.sqlite.lock
```

If the directory is nonempty, investigate its contents before removing anything.
Keep the SQLite `-journal`, `-wal` and `-shm` files. Run resume or update to let SQLite recover before reading the saved job. For `unix-dotfile` jobs, the converter holds the dotfile lock while SQLite performs rollback using its native locks. If recovery fails on the mount, place the database and its recovery files together on a local disk and retry. Keep the registered terrain sources and cache files at their recorded paths.

## References

- [Ubuntu mount.cifs manual](https://manpages.ubuntu.com/manpages/jammy/man8/mount.cifs.8.html)
- [Ubuntu persistent CIFS mounts](https://ubuntu.com/server/docs/how-to/samba/mount-cifs-shares-permanently/)
- [SQLite VFS protocols and mixed-lock warning](https://sqlite.org/vfs.html)
- [SQLite over network filesystems](https://sqlite.org/useovernet.html)
