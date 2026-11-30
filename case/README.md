# 3D-printed case: Waveshare 7.5" e-Paper HAT (V2) + Raspberry Pi 3 A+ or Pi Zero

![Preview](preview.png)

Two parts, no supports needed. Print the front frame plus **one** back cover, the one for your Pi:

| File | What it is | Size | Print orientation |
|---|---|---|---|
| `case_front.stl` | Front frame: window, panel pocket, screw columns | 189 × 130 × 30 mm | **Front face down** (as exported) |
| `case_back_pi3a.stl` | Back cover for a **Raspberry Pi 3 Model A+**: Pi posts, 4 panel supports, 2 wall-mount keyholes, vents | 184 × 125 × 26 mm | **Outside face down** (as exported) |
| `case_back_pizero.stl` | Same back cover, with posts for a **Pi Zero / Zero 2 (W/WH)** | 184 × 125 × 26 mm | **Outside face down** (as exported) |
| `case_feet.stl` | Optional: two slide-on feet to stand it on a desk, tilted 15° back | 2 × ~71 × 25 × 25 mm | **Lying on their side** (as exported) |

![Where the Pi 3 A+ goes](pi3a-layout.png)

## Print settings (FDM)

- **Material:** PLA or PETG, black looks most like a picture frame
- **Layer height:** 0.2 mm, **walls:** 3, **infill:** 15–20 %
- **Supports:** none
- **Bed size:** at least 190 × 130 mm (most current printers are fine)
- **Plastic:** roughly 80–110 g in total (both parts are thin-walled, so most of it is perimeter)

When ordering from a print service (e.g. Craftcloud), upload both STL files and choose "FDM, PLA, standard quality".

## Also needed

- 4 × M3 self-tapping screws, ~10–12 mm (cover → frame corners)
- 4 × M2.5 self-tapping screws, ~5–6 mm (Pi → cover posts)
- Optional: 4 small felt or foam pads (~1 mm) for the tips of the panel supports

## Assembly

1. Lay the front frame face down on a soft cloth. Drop the e-paper panel in, **display side down**, with its ribbon cable at the **bottom edge**, where the gap in the ledge is.
2. Stick the felt/foam pads on the tips of the 4 tall posts on the back cover. They hold the panel gently in place without pressing on the glass.
3. Screw the Pi onto the 4 small posts on the cover, components facing up, with its **GPIO header towards the bottom edge** (the posts are symmetric, so it fits either way round). Then plug the driver HAT onto the header. This puts the HAT right next to where the panel's ribbon cable comes out; the Pi's ports face up, where there's room for the plug.
4. Connect the panel's ribbon cable to the HAT (flip the black latch up, insert, latch down).
5. Plug the micro-USB cable into the Pi's **PWR** port and lead it out through the notch in the bottom wall.
6. Put the cover on and fix it with the 4 M3 screws.
7. **On a desk:** slide the two feet onto the bottom edge, one near each end (about 3–4 cm in from the corners), with the low lip at the front. The frame leans back 15°, and the power cable comes out of the notch in the middle and runs back between the feet; the frame sits about 8 mm above the desk there, so the cable isn't squashed.

   ![Side view of the frame standing in a foot](feet-side-view.png)

8. **On a wall** (instead of the feet): two screws in the wall, 90 mm apart and level. Fit the screw heads (≤ 8 mm) into the wide part of the keyholes and slide the frame down.

## Before you print: two things to check

These come from the official dimensions, but I couldn't test-fit real parts:

- **Window position.** The panel's pixels aren't centred on the glass: the bottom (ribbon-cable) edge has a wider dead border. The window's bottom edge is raised 6 mm to hide it, fitted to a real panel. If a sliver of border still shows, or the window cuts off pixels, change `WINDOW_BOTTOM_RAISE` in `make_case.py` (bigger = bottom edge higher).
- **Ribbon cable reach.** The Pi sits right at the bottom of the cover, so the driver HAT is close to where the panel's ribbon cable comes out. I couldn't confirm the exact position of the HAT's connector, so hold the parts together once you have them. `PI_EDGE_GAP` moves the Pi.

## Changing the design

Every size is in the `PARAMETERS` block (the feet's tilt and size are `FOOT_*`) at the top of `make_case.py`. Edit and run:

```bash
python3 make_case.py
```

It only needs Python and numpy, and rewrites all the STL files. To support another board, add it to `BOARDS`.
