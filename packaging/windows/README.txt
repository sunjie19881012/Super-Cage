Super Cage for Windows 10 and Windows 11 (x64)

Install Super Cage for the current Windows user. On the Shortcuts page, choose a
desktop shortcut and Start menu entries. Both are selected on a fresh install.
Upgrades remember the selection and replace the shortcuts of older
versions named "Cage".
Open Super Cage from either selected location.
For a first installation, the default is D:\Cage when D: is a local fixed
drive, or %LOCALAPPDATA%\Programs\Cage otherwise. Upgrades keep the existing
installation folder. You can choose another location in the installer.
No Go, Node.js, .NET SDK, QEMU, OpenSSH or Clash installation is required.
The installer includes the Microsoft WebView2 offline runtime installer.

Requirements: Windows 10 22H2 (build 19045) or Windows 11, Intel/AMD 64-bit
processor with hardware virtualization enabled, and Windows Hypervisor Platform.
Enable Windows Hypervisor Platform in "Turn Windows features on or off", then
restart Windows if Super Cage reports that the hypervisor is unavailable.
Windows on ARM and 32-bit Windows are not supported by this package.

In Super Cage, choose an environment data folder before starting the environment if
you want the Linux image, cache and virtual disks on another drive. Configure
your own proxy and start the environment to download the Linux image and tools.
Proxy service and Claude account are not included. Changes to shared projects
affect the original files.

Updates preserve the Super Cage configuration, virtual disk and project files.
Projects and links inside the installation folder are retained. Modified files
that conflict with the new program, and unrecognized libraries in program load
directories, are kept in Cage-preserved-files inside that folder. Changes made
during installation can also be retained in its late-* subdirectories.
If recovery is interrupted, a .cage-installation.json record beside the
application folder identifies the retained installation, staged and backup
folders. Keep the record and those folders until recovery is complete.
Automatic updates stop application launch while recovery remains incomplete.
Stop the environment and quit Super Cage before running an installer manually.
The installer and uninstaller then ask the remaining background services to end.
They never stop a running environment; follow the message and choose Retry.
In-app updates stop the environment after your confirmation, verify the new
installer and publisher, and restart the application after installation.
If installation fails while the original program is intact, Super Cage reopens it
without replacing its directory. If the new version cannot become ready, Super Cage
attempts to restore the previous program and keeps the latest personal files.
Unsigned development builds cannot install automatic updates.

When upgrading from Windows v0.1.7 to a version containing the updater fix,
install the full fixed package manually once. Save work, stop the environment,
and quit Super Cage, then run the installer under the same Windows user and keep the
existing installation folder. Accounts, configuration, credentials, projects
and environment disks are preserved. After checking the reopened application,
use in-app updates for subsequent versions. Resolve any pending recovery record
before attempting another installation.

Uninstall using Windows Settings > Apps > Installed apps (Windows 11) or
Apps & features (Windows 10). Uninstall removes application files and shortcuts.
It preserves user data in %USERPROFILE%\.claude-cage and all shared projects.
If personal files remain inside the installation folder, the folder remains
available for a later installation.
Microsoft WebView2 is a shared runtime and is not removed by Super Cage uninstall.

Getting started: https://github.com/sweetcornna/Super-Cage/blob/main/docs/windows.md
Issues: https://github.com/sweetcornna/Super-Cage/issues
