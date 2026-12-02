# Post-processing captured beam data

Run `run_postprocess.cmd`, then choose a capture folder. From an activated application environment, run `python postprocess_app.py "path to capture"`. No cameras are required. The window uses the live application's Qt theme and X/Y line plots.

Portable updates arrive from GitHub's latest stable release, not from a feature branch. When upgrading an existing v1.1.1 portable installation to v1.1.2 or later, close and launch the app once more after installation to expose `run_postprocess.cmd` in the original folder. Existing launchers, camera configuration, backgrounds and captures stay in place. A fresh portable ZIP already includes the launcher. Source checkouts use `setup.cmd` and do not automatically pull Git changes.

The viewer reads current compact sessions, earlier `raw_data` / `human_readable` sessions, and Code_Refined sessions containing `NF.csv`, `FF.csv`, and `DF.csv`. The Beam Alignment tab shows available measurements over a selected time range alongside saved images. Separate tabs show nominal PID, recorded spectra, all CSV tables, and session metadata/notices. Unavailable metrics are not reconstructed. Invalid centroid measurements appear as gaps. Older captures without saved reference coordinates cannot supply displacement from reference. Image times are asynchronous and do not imply synchronized camera exposures.

## Image brightness and storage

Mono12 images contain values from 0 to 4095 inside a uint16 container. A generic image viewer may map those values against 65535 and make the image look faint. Auto contrast and optional median-floor removal affect only the post-processing preview, matching the live viewing approach. They do not change saved intensities, bit depth, or recorded measurements.

New image captures use uncompressed TIFF with native unsigned pixel values. Each TIFF has a `.tiff.json` sidecar describing its original dimensions, crop, sensor origin, timing, and pixel format. Keep the sidecar with the image. Previously saved PNG and TIFF images remain readable. Earlier NPY stream recording remains uncompressed and readable. Uncompressed images use more disk space than compressed PNGs, so verify sustained recording performance with the cameras before relying on a required rate.

## Save only an area of interest

In each live camera's Settings window, open **Saved-image area**, enable cropping, enter X/Y origin and width/height in delivered-frame pixels, then apply the area. Leave cropping disabled to save the full frame. This setting changes only future saved images. It does not crop camera acquisition, change analysis regions, move centroid references, or reset PID history. Live changes are session settings; use the existing configuration save workflow if you want to persist them.

In the post-processing image panel, select a saved frame, enter X/Y/W/H relative to that saved image, and use **Export saved-image AOI**. Choose a new filename. Export keeps the original capture unchanged and records the accumulated sensor-coordinate origin. Full-frame measurement coordinates remain full-frame coordinates after either kind of crop. A crop is not a recalibration or a new centroid analysis.

## Scope

The application still computes nominal PID output only. This change adds no actuator commands and makes no claim of verified camera throughput or mirror response time. Hardware acquisition tests remain necessary.
