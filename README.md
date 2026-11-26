# WeftLedger

WeftLedger is a local textile-roll photo inspection workbench. Import photographs of a roll, use photographed rulers to read physical distances, confirm defects, reserve or issue inspected stock, and save printable evidence.

## Run

```sh
docker compose up --build
```

Open http://127.0.0.1:8142/ and choose **Load synthetic sample** to try the workflow on five generated textile photographs. The sample describes synthetic training materials. The source photos, their normalized thumbnails, and the SQLite workbench database live in the Compose volume. Stop with Ctrl+C or `docker compose down`. Recreating the service preserves this volume. Set `WEFTLEDGER_PORT` before running Compose to select another host port.

For a Python 3.11 environment, install the pinned packages from `requirements.txt` and run `./start.sh`. The default local data directory is `.weftledger`. Set `WEFTLEDGER_DATA` to an independent data directory for each instance. This app is intended for localhost.

## Inspect a roll

- **Photo lab** opens original pixel coordinates, single-pixel loupe, rulers, measured point traces and bright/dark image profiles. Draw a rectangle when the tool asks for an area and click consecutive points for a trace. The synthetic sample provides known selections through **Use sample marks**.
- **Measure** includes directional thread spacing, yarn skew, bow and visible selvedge or usable width. One ruler gives a uniform scale. Rulers from sufficiently different directions can estimate the two image-axis scales.
- **Inspect** includes local contrast candidates, gap along a splice, surface pills and fibres, reference-card illumination, and shade comparisons and groups. Save a contrast scan before marking one of its candidates. Confirm or dismiss marks in **Defects**.
- **Defects** can also merge confirmed broken-warp (`missing-thread`) marks from two aligned photos into one physical warp. A saved **Align photos** registration supplies the translation; a cross-photo continuation is accepted only when both aligned originals show the same dark missing-thread gap, so covered cloth breaks the evidence and good cloth in one frame can never bridge into a mark in the other. Try both retention policies — prefer the longest photographed trace, or prefer a trace clear in both photos — before adopting a plan. The grouping is identical under both; only the chosen trace changes, and the evidence image highlights it.
- **Compare** includes printed motif spacing, matching a motif to another photo, aligning two overlapping photos, before/after wear, physical swatch shrinkage, and planar perspective correction. Paired tools use corresponding points or regions in both original photographs. Registered views and rectified swatches include original-pixel lookup.
- **Cut room** suggests clear, dimensioned cut intervals with optional print-phase alignment. Keep a draft, hold material, or issue the ticket. A confirmed major or critical defect blocks that interval. Each ticket opens photographed source evidence for the reserved and finished piece bounds.
- **Roll atlas** shows calibrated photo coverage, overlaps, missing regions, source lookup by physical roll coordinate, a strip image, sampling routes, and photo-based roll grades from confirmed marks. Lot grading scores each adopted broken-warp group once, using the union of the trace lengths actually photographed (unphotographed gaps never count) placed in the longest-mark scoring band; unmerged defects are graded as before.
- **Paper proofs** freeze a selection of original photos, measurements, defects and tickets into an indexed PDF proof. Saved inspection figures and CSV exports keep their source photograph identity.

## Image inputs and limits

Select single-frame JPEG, PNG, TIFF or WebP files, with sides of 24–6500 pixels, up to 16 megapixels and an 18 MiB upload limit. EXIF orientation is applied before storing a normalized RGB PNG. The original-position ruler uses the photo origin and the sign of increasing roll distance; image Y grows downward. Selections and outputs preserve normalized source coordinates.

Image tools cap analysis areas and chart samples. Registration assumes equal-scale translation and swatch rectification assumes one plane. Shade readings are estimates in camera sRGB under matching light. Reference-card checks require a matte neutral card, and camera pose, focus, lighting and calibration affect all physical estimates. Grade cards use the declared roll width and calibrated longitudinal coverage. The cut register tracks along-roll reservations across the full physical width.

The demo image generator lives in `scripts/make-demo.py`. The checked-in sample assets make generation unnecessary for normal startup. To reproduce the Python backend source count, run `python3 scripts/count_backend.py --project-root . --source-root backend`.
