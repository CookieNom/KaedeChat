# Self-hosted macOS runner

macOS and iOS jobs run on the `kaede-mac` label: client releases, signing,
TestFlight uploads, native package builds and most of CI. Two CI jobs stay on
NoMac (`nomac`) for the macOS release input check and the Intel desktop build.
The iOS build waits for the podspec checks. Other platforms can proceed while
NoMac is queued. Each job on this Mac gets a fresh
copy of the `kaede-ci-base` Tart VM, which is deleted afterwards. Signing
secrets still come from GitHub Actions secrets.

The repository is public. Keep **Settings → Actions → General → Require approval
for all external contributors** enabled, and read a pull request's workflow and
build changes before approving its run. Never register the host itself as a
runner.

## Set up the Mac

You need a logged-in Apple Silicon Mac with `tart`, `softnet`, and a base VM with
Xcode 27:

```sh
brew install openai/tools/tart openai/tools/softnet
tart clone ghcr.io/cirruslabs/macos-tahoe-xcode:27.2 kaede-ci-base
tart set kaede-ci-base --cpu 8 --memory 12288
```

Skip the clone if `kaede-ci-base` already exists.

1. Let Tart start softnet without a password prompt. Repeat after upgrading
   softnet if the runner log asks for a sudo password.

   ```sh
   echo "$USER ALL=(root) NOPASSWD: $(brew --prefix)/bin/softnet" |
     sudo tee /etc/sudoers.d/softnet
   sudo chmod 440 /etc/sudoers.d/softnet
   ```

2. Copy this folder to `~/kaede-runner` on the Mac, then prepare the VM:

   ```sh
   bash ~/kaede-runner/prepare-base.sh
   ```

3. Save the private key of the repository's GitHub App as `~/.kaede-ci/app.pem`
   and run `chmod 600` on it. The app needs **Administration: Read and write**. To
   use a different app, set `KAEDE_RUNNER_APP_ID`,
   `KAEDE_RUNNER_INSTALLATION_ID` or `KAEDE_RUNNER_APP_KEY` in the plist's
   `EnvironmentVariables`.

4. Start the service:

   ```sh
   sed "s|__HOME__|$HOME|g" ~/kaede-runner/chat.kaede.runner.plist \
     > ~/Library/LaunchAgents/chat.kaede.runner.plist
   launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/chat.kaede.runner.plist
   ```

An idle runner named `kaede-job-1-…` should appear under **Settings → Actions →
Runners**. Logs are in `~/Library/Logs/kaede-runner.log`.

## Maintain it

Stop the service before changing the base VM, and start it again afterwards:

```sh
launchctl bootout gui/$(id -u)/chat.kaede.runner
tart stop kaede-job-1; tart delete kaede-job-1
bash ~/kaede-runner/prepare-base.sh
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/chat.kaede.runner.plist
```

Run `prepare-base.sh` monthly so the GitHub runner does not go stale. Update the
Rust version in it when the workflows change theirs.

Jobs on this Mac run one at a time and wait in GitHub's queue while the Mac is busy or off.
GitHub cancels a job that has waited 24 hours. After a restart, log in to the Mac
before the runner can start; FileVault rules out automatic login.

Rebuilding desktop WebRTC also needs `/Applications/Xcode_26.3.app` in the base
VM. Other jobs do not.
