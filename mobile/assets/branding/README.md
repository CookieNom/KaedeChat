# App icons

App icons come from the shared desktop artwork at
`desktop/tauri/src-tauri/icons/icon.png`. When it changes, resize it with
Lanczos filtering and keep the source lossless. Never commit signing material.

| Target | Where | Sizes |
| --- | --- | --- |
| Android launcher | `mipmap-*` in `mobile/android/app/src/main/res/` | 48, 72, 96, 144, and 192 px |
| iOS | `mobile/ios/Runner/Assets.xcassets/AppIcon.appiconset/` | Listed in its `Contents.json` |
| Google Play | `mobile/android/google-play-icon.png` | 512 px |

The iOS and Google Play icons must be opaque, so flatten them onto the logo's
dark background (`#171614`).

Android 8 and later use `res/mipmap-anydpi-v26/ic_launcher.xml` instead: a
full-bleed dark background with a vector bubble in front, which avoids the
white wrapper Android puts around legacy icons. Keep the bubble inside the
central 66dp safe circle of the 108dp canvas, and don't add a second
rounded-square background. Older versions fall back to the PNGs.
