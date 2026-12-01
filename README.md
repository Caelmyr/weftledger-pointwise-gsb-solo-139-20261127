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
- **Splice patch order** starts from a saved **Splice gap** reading on the same photo. It lists the bands whose measured gap exceeds your limit, keeps one fixed-width stock run per band range, and offers only plans whose straight strips cover every over-limit band seam plus your allowance on both sides. Strips run across the cloth and stop at band boundaries; unread bands are never crossed. When one strip leaves a wider seam than two narrower strips, both real sizes, placements and covered areas are shown so you can choose.
- **Patch trial lay check** opens the return photograph. Drag boxes over reflections first; those boxes are held pending and never read as cloth or as marker. The whole return photo is checked for the chosen marker colour along every adopted strip, band by band. Open faults name the strip and the missing run. A confirmed trial lay is recorded only when every adopted strip has independent continuous marker evidence, and it keeps the original seam reading, the adopted strips and the return photo together in the proof.
- **Compare** includes printed motif spacing, matching a motif to another photo, aligning two overlapping photos, before/after wear, physical swatch shrinkage, and planar perspective correction. Paired tools use corresponding points or regions in both original photographs. Registered views and rectified swatches include original-pixel lookup.
- **Cut room** suggests clear, dimensioned cut intervals with optional print-phase alignment. Keep a draft, hold material, or issue the ticket. A confirmed major or critical defect blocks that interval. Each ticket opens photographed source evidence for the reserved and finished piece bounds.
- **Roll atlas** shows calibrated photo coverage, overlaps, missing regions, source lookup by physical roll coordinate, a strip image, sampling routes, and photo-based roll grades from confirmed marks.
- **Paper proofs** freeze a selection of original photos, measurements, defects and tickets into an indexed PDF proof. Saved inspection figures and CSV exports keep their source photograph identity.

## Image inputs and limits

Select single-frame JPEG, PNG, TIFF or WebP files, with sides of 24–6500 pixels, up to 16 megapixels and an 18 MiB upload limit. EXIF orientation is applied before storing a normalized RGB PNG. The original-position ruler uses the photo origin and the sign of increasing roll distance; image Y grows downward. Selections and outputs preserve normalized source coordinates.

Image tools cap analysis areas and chart samples. Registration assumes equal-scale translation and swatch rectification assumes one plane. Shade readings are estimates in camera sRGB under matching light. Reference-card checks require a matte neutral card, and camera pose, focus, lighting and calibration affect all physical estimates. Grade cards use the declared roll width and calibrated longitudinal coverage. The cut register tracks along-roll reservations across the full physical width.

The demo image generator lives in `scripts/make-demo.py`. The checked-in sample assets make generation unnecessary for normal startup. To reproduce the Python backend source count, run `python3 scripts/count_backend.py --project-root . --source-root backend`.
