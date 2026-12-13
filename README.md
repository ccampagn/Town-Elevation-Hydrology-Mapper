# NJ Town Elevation Maps

`njtown.py` makes a printable elevation map for each New Jersey municipality (Census county subdivision). For every town it downloads and prepares the data, builds an ArcGIS Pro project, and exports a letter-size PDF with a title, legend, north arrow and scale bar in miles.

`collect_pdfs.py` copies every town's PDF into one folder.

## What's on each map

| Layer | Source | Notes |
|---|---|---|
| Elevation (ft) | USGS 3DEP 1/3 arc-second DEM | Clipped to the town, projected to 10 m cells, converted to feet. Values below 0 are set to 0. Shown with the "Elevation #1" color ramp at 45% transparency. |
| Hillshade | Made from the DEM | Sun from the NW at 35°. Vertical exaggeration scales with relief (3× to 10×), so flat towns still show texture. |
| Wetlands | NJDEP Wetlands 2020 (ArcGIS feature service) | Merged into one light-blue shape. If the service doesn't respond after 4 tries, the town is mapped without wetlands. |
| Water | NHDPlus HR (EPA snapshot 2022) | Lakes/ponds and reservoirs clipped to the town; river polygons clipped to the town plus 100 m. Sea/ocean is left out. Named lakes over 0.05 km² are labeled once. |
| Streams | NHDPlus HR flowlines + VAA table | Clipped to the town plus 100 m and drawn thicker by stream order. Each named stream is labeled once, on its longest piece. |
| Roads | OpenStreetMap (via OSMnx) | Downloaded once per county. Highways, major roads and local roads in three line widths, dark grey. |

Town boundaries come from the Census TIGER/Line county subdivisions (2025) via `pygris`.

## Requirements

- **ArcGIS Pro 3.0 or later**, with the **Spatial Analyst** extension (used for `Con` and `Hillshade`). Run the script with ArcGIS Pro's Python environment, or a clone of it.
- Python packages: `pygris`, `geopandas`, `osmnx`, `pyogrio`, `shapely`, `pandas`, `requests`.
- The NHDPlus HR New Jersey file geodatabase (EPA snapshot 2022), downloaded and unzipped into the project folder. The script expects it at:
  ```
  C:/DEM/NJ_town/nhdplus_epasnapshot2022_nj.gdb
  ```
  Change the `gdb` line if yours is elsewhere.
- An internet connection, for the DEM tiles, wetlands, roads and town boundaries.

## Running it

Map one county:

```
python njtown.py "Cape May"
```

Map all 21 counties (leave the county off):

```
python njtown.py
```

County names must match the list in `NJ_COUNTIES` (e.g. `Burlington`, `Cape May`). The script prints `Working on <town>` as it starts each town.

Then gather the PDFs into one folder:

```
python collect_pdfs.py
```

This copies each town's PDF to `C:/DEM/NJ_town/all_maps`, named `<County>_<Town>.pdf`. The county stays in the name because some town names, like Washington Township, appear in more than one county.

## Output

```
C:/DEM/NJ_town/
├── nhdplus_epasnapshot2022_nj.gdb   NHDPlus HR data (you put this here)
├── tiles/                       shared DEM tiles, downloaded once and reused
├── osm_cache/                   cached OpenStreetMap downloads
├── all_maps/                    every PDF, after running collect_pdfs.py
└── <County>/
    └── <Town>/
        ├── elevation_ft_10m.tif
        ├── hillshade_10m.tif
        ├── wetlands.shp         only if the town has wetlands
        ├── waterbodies.shp
        ├── streams.shp
        ├── roads.shp
        ├── <Town name>_map.aprx ArcGIS Pro project
        └── <Town>.pdf           the finished map
```

`<Town>` is the Census name in title case with underscores, e.g. `Medford_Township`. Each town's temporary `work/` folder is deleted when that town is finished.

## Map layout

Letter size (8.5 × 11 in), portrait, exported at 300 dpi.

- **Title:** "Township Elevation & Hydrography", 18 pt Arial Bold, centered at the top.
- **Map frame:** 0.5 to 8.0 in across, 0.5 to 10.1 in up.
- **Legend:** top left, 2 in wide, no title. Shows Elevation (ft), Water, Wetlands and Roads; Hillshade and Streams are hidden. The Roads and Elevation headings are turned off.
- **Scale bar:** bottom left, 2.5 in wide, in miles (labeled "mi") with 1-mile divisions ("Alternating Scale Bar 1" style).
- **North arrow:** bottom right, 0.5 in tall ("ArcGIS North 1" style).

## Settings you may want to change

These are near the top of `njtown.py`:

| Setting | Default | What it does |
|---|---|---|
| `CELL_M` | `10` | DEM cell size in meters |
| `MIN_LAKE_KM2` | `0.05` | Smallest lake that gets a label (km²) |
| `MIN_VERTICAL_EXAGGERATION`, `MAX_VERTICAL_EXAGGERATION` | `3`, `10` | Range of hillshade exaggeration |
| `RELIEF_REFERENCE_FT` | `4500` | Higher values give more exaggeration to flat towns |
| `HILLSHADE_ALTITUDE` | `35` | Sun angle for the hillshade |
| `WATER_BLUE`, `WETLAND_COLOR` | RGB lists | Water and wetland colors |

The map title is set in the `createTextElement` call near the end of the script.

## Notes

- Re-running is safe: existing outputs are overwritten, and DEM tiles and OSM data that are already downloaded are reused.
- A town with no DEM tile available is skipped, with a message.
- All paths, including the NHDPlus geodatabase, are hard-coded under `C:/DEM/NJ_town`. To run it on another machine or drive, edit `tiles_dir`, `town_dir`, `gdb` and `ox.settings.cache_folder` in the script.
- All of New Jersey is in UTM zone 18N, so every map uses NAD83 / UTM 18N (EPSG:26918).
- `EXPORT_DPI`, `WETLAND_STYLE`, `OUT_ROOT` and `NHD_ROOT` are defined but not used.