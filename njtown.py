import os
import math
from pygris import county_subdivisions, roads, area_water
import time
import warnings
warnings.filterwarnings("ignore", message="Measured \\(M\\) geometry")      # NHD measures, harmless
warnings.filterwarnings("ignore", message="organizePolygons")               # big NHD polygons, harmless
import arcpy
import shutil
import sys
from shapely.geometry import box
import requests
from arcpy.sa import *
import geopandas as gpd
import pyogrio
import pandas as pd
import shapely
import osmnx as ox
import pyogrio

ox.settings.cache_folder = "C:/DEM/NJ_town/osm_cache"     # re-runs reuse the download
ox.settings.requests_timeout = 600
MIN_LAKE_KM2 = 0.05                   # smallest lakes drawn
TILE_URL = ("https://prd-tnm.s3.amazonaws.com/StagedProducts/Elevation/13/"
            "TIFF/current/{name}/USGS_13_{name}.tif") 
REQUEST_TIMEOUT, EXPORT_DPI = 600, 600
MIN_VERTICAL_EXAGGERATION, MAX_VERTICAL_EXAGGERATION = 3, 10
RELIEF_REFERENCE_FT = 4500
HILLSHADE_ALTITUDE, HILLSHADE_CLIP_PERCENT = 35, 1.0
OUT_ROOT=""
NHD_ROOT = os.path.join(OUT_ROOT, "nhdplus")      # one shared download folder for every town
WATER_BLUE = [0, 92, 230]
WETLANDS_URL = ("https://services1.arcgis.com/QWdNfRs7lkPq4g4Q/arcgis/rest/services/"
                "Wetlands_2020/FeatureServer/14/query")
WETLAND_STYLE = {"Tidal / coastal wetland": [70, 150, 190],      # blue-teal
                 "Freshwater wetland":      [90, 170, 120]}      # green-teal
WETLAND_COLOR = [191, 217, 242]                         # light blue

def tile_name(lat_south, lon_west):
    """USGS tile name, by the cell's NORTH-west corner (40-41N, 75-74W -> n41w075)."""
    ns = "n" if lat_south + 1 >= 0 else "s"
    ew = "w" if lon_west < 0 else "e"
    return f"{ns}{abs(lat_south + 1):02d}{ew}{abs(lon_west):03d}"

def tiles_for(geom_ll, pad_deg=0.002):
    """Names of the 1-degree tiles a lon/lat geometry touches."""
    g = geom_ll.buffer(pad_deg)
    x0, y0, x1, y1 = g.bounds
    return sorted(tile_name(lat, lon)
                  for lat in range(math.floor(y0), math.floor(y1) + 1)
                  for lon in range(math.floor(x0), math.floor(x1) + 1)
                  if box(lon, lat, lon + 1, lat + 1).intersects(g))

def get_wetlands(shape):
    """NJDEP 2020 wetlands for one town, as one merged shape."""
    x0, y0, x1, y1 = shape.to_crs(4326).total_bounds
    feats, offset = [], 0
    while True:
        params = {"where": "1=1", "geometry": f"{x0},{y0},{x1},{y1}", "geometryType": "esriGeometryEnvelope",
                  "inSR": 4326, "outSR": 4326, "outFields": "OBJECTID", "f": "geojson",
                  "resultOffset": offset, "resultRecordCount": 1000}
        page = None
        for attempt in range(4):                                  # the server sometimes times out or is busy
            try:
                resp = requests.get(WETLANDS_URL, params=params, timeout=REQUEST_TIMEOUT)
                resp.raise_for_status()
                page = resp.json()
                if "error" not in page:
                    break
                page = None
            except (requests.RequestException, ValueError):
                pass
            time.sleep(5 * (attempt + 1))                         # wait 5, 10, 15, 20 s, then try again
        if page is None:
            print("    wetlands service not responding -- this town is mapped without wetlands")
            return gpd.GeoDataFrame(columns=["TYPE", "geometry"], geometry="geometry", crs=DEM_CRS)
        feats += page.get("features", [])
        if len(page.get("features", [])) < 1000:
            break
        offset += 1000
    if not feats:
        return gpd.GeoDataFrame(columns=["TYPE", "geometry"], geometry="geometry", crs=DEM_CRS)
    w = gpd.GeoDataFrame.from_features(feats, crs=4326).to_crs(DEM_CRS)
    w = gpd.GeoDataFrame({"TYPE": ["Wetland"]}, geometry=[w.union_all()], crs=DEM_CRS)
    return w.clip(shape, keep_geom_type=True)

def download(url, path, label):
    """Stream a file to disk with retries; skip it if it's already there."""
    if os.path.exists(path) and os.path.getsize(path) > 0:
        return True
    try:
        print(f"    downloading {label}")
        with requests.get(url, stream=True, timeout=REQUEST_TIMEOUT) as r:
            r.raise_for_status()
            with open(path + ".part", "wb") as f:
                for chunk in r.iter_content(chunk_size=4 * 1024 * 1024):
                    f.write(chunk)
        os.replace(path + ".part", path)
        return True
    except requests.exceptions.RequestException as e:
        print(f"    {label}: download failed: {e}")
    return False

def tile_url(name):
    """Usual fixed address, or -- only if missing -- the newest USGS listing."""
    url = TILE_URL.format(name=name)
    try:
        if requests.head(url, timeout=60).status_code == 200:
            return url
    except requests.RequestException:
        pass
    lat = int(name[1:3]) * (1 if name[0] == "n" else -1)        # "n40w075" -> 40, -75 (tile's NW corner)
    lon = int(name[4:7]) * (-1 if name[3] == "w" else 1)
    try:
        items = requests.get("https://tnmaccess.nationalmap.gov/api/v1/products", timeout=REQUEST_TIMEOUT,
            params={"datasets": "National Elevation Dataset (NED) 1/3 arc-second", "prodFormats": "GeoTIFF",
                    "bbox": f"{lon + .4},{lat - .6},{lon + .6},{lat - .4}", "max": 50}).json()["items"]
        return max((it for it in items if f"_{name}" in it["downloadURL"]),
                   key=lambda it: it.get("publicationDate", ""))["downloadURL"]
    except Exception:
        return None

def read_layer(gdb, layer, bbox):
    """Read an NHDPlus HR layer with lower-case field names. Some watersheds' files say
    "NAD83", others "NAD83 + NAVD88 height" -- same positions, so label them all
    plain NAD83 (EPSG:4269) so they can be combined."""
    g = gpd.read_file(gdb, layer=layer, bbox=bbox)
    g.columns = [c.lower() if c != "geometry" else c for c in g.columns]
    return g.set_crs(4269, allow_override=True)

def read_cols(gdb, layer, wanted):
    """Read a table without geometry, matching field names regardless of capitalisation."""
    names = {n.lower(): n for n in pyogrio.read_info(gdb, layer=layer)["fields"]}
    df = pyogrio.read_dataframe(gdb, layer=layer, read_geometry=False,
                                columns=[names[w.lower()] for w in wanted])
    df.columns = [c.lower() for c in df.columns]
    return df

def add(path, name):
    lyr = new_map.addDataFromPath(os.path.normpath(path))
    lyr.name = name
    return lyr

# Counties to map: pass one on the command line (python njtown.py "Cape May"), or leave it blank for all 21
STATE = "New Jersey"
NJ_COUNTIES = ["Atlantic", "Bergen", "Burlington", "Camden", "Cape May", "Cumberland", "Essex",
               "Gloucester", "Hudson", "Hunterdon", "Mercer", "Middlesex", "Monmouth", "Morris",
               "Ocean", "Passaic", "Salem", "Somerset", "Sussex", "Union", "Warren"]
COUNTIES = [" ".join(sys.argv[1:])] if sys.argv[1:] else NJ_COUNTIES
tiles_dir = os.path.join(f"C:/DEM/NJ_town", "tiles")
DEM_EPSG = 26918                      # NAD83 / UTM zone 18N, which covers all of New Jersey
DEM_CRS = f"EPSG:{DEM_EPSG}"
dem_sr = arcpy.SpatialReference(DEM_EPSG)
CELL_M = 10                           # 10 m cells; UTM zone picked per county (all of NJ is 18N)
arcpy.env.overwriteOutput = True      # a town that crashed mid-run can't block the next run

# NHDPlus: the VAA table has no shapes, so read it once for the whole state, not per town
gdb = r"C:/Users/chris/Downloads/nhdplus_epasnapshot2022_nj_fgdb/nhdplus_epasnapshot2022_nj.gdb"
vaa_all = read_cols(gdb, "nhdplusflowlinevaa_nj", ["nhdplusid", "streamorde", "streamcalc"])


for COUNTY in COUNTIES:
    print(f"Mapping every town in {COUNTY} County, {STATE}")
    subs = (county_subdivisions(state=STATE, county=COUNTY, cb=False, year=2025, cache=True).to_crs(epsg=4269))
    ROAD_CLASS = {
        "motorway": "Highway", "motorway_link": "Highway", "trunk": "Highway", "trunk_link": "Highway",
        "primary": "Major road", "primary_link": "Major road", "secondary": "Major road", "secondary_link": "Major road",
        "tertiary": "Local road", "residential": "Local road", "unclassified": "Local road",
    }
    area = subs.to_crs(DEM_CRS).union_all().buffer(500).simplify(200) 
    osm = ox.features_from_polygon(gpd.GeoDataFrame(geometry=[area], crs=DEM_CRS).to_crs(4326).union_all(),
                                   tags={"highway": list(ROAD_CLASS)})
    osm = osm[osm.geom_type.isin(["LineString", "MultiLineString"])]
    roads_all = gpd.GeoDataFrame(
        {"CLASS": osm["highway"].map(ROAD_CLASS),
         "NAME": osm["name"].fillna("") if "name" in osm else ""},
        geometry=osm.geometry.values, crs=4326).to_crs(DEM_CRS)
    for i, row in subs.iterrows():
        print(f"Working on {row['NAMELSAD']}")
        town = row["NAMELSAD"].title().replace(" ", "_")            
        town_dir = f"C:/DEM/NJ_town/{COUNTY}/{town}"
        os.makedirs(town_dir, exist_ok=True)
        out = lambda name: os.path.join(town_dir, name)
        work = os.path.join(town_dir, "work")
        os.makedirs(work, exist_ok=True)
        muni_shp = os.path.join(work, "municipal_boundaries.shp")
        subs.loc[[i]].to_crs(DEM_CRS)[["NAMELSAD", "geometry"]].to_file(muni_shp)
        tile_paths = []
        #DEM
        for tid in tiles_for(subs.geometry.loc[i]):                   
            path = os.path.join(tiles_dir, f"USGS_13_{tid}.tif")
            if not os.path.exists(path):
                url = tile_url(tid)
                if url is None or not download(url, path, f"10 m tile {tid}"):
                    print(f"    {tid}: not available -- the map may have a gap there.")
                    continue
            tile_paths.append(path)
        if not tile_paths:
            print(f"  no DEM tiles for {row['NAMELSAD']} -- skipped")
            continue
        mosaic = tile_paths[0]
        if len(tile_paths) > 1:
            mosaic = os.path.join(work, "mosaic.tif")
            arcpy.management.MosaicToNewRaster(
                tile_paths, work, "mosaic.tif",
                arcpy.Describe(tile_paths[0]).spatialReference,
                "32_BIT_FLOAT", number_of_bands=1, mosaic_method="LAST")
        clipped = os.path.join(work, "clipped_ll.tif")
        arcpy.management.Clip(mosaic, "#", clipped, muni_shp, "-9999", "ClippingGeometry", "NO_MAINTAIN_EXTENT")
        projected = os.path.join(work, "projected.tif")
        arcpy.management.ProjectRaster(clipped, projected, dem_sr, "BILINEAR", str(CELL_M))
        dem_path = out("elevation_ft_10m.tif")
        Con(Raster(projected) < 0, 0, Raster(projected) * 3.28084).save(dem_path)
        arcpy.management.ClearWorkspaceCache()
        for f in (os.path.join(work, "mosaic.tif"), clipped, projected):
            if os.path.exists(f):
                arcpy.management.Delete(f)
        arcpy.management.CalculateStatistics(dem_path)
        dem_max = float(arcpy.management.GetRasterProperties(dem_path, "MAXIMUM").getOutput(0))
        dem_min = float(arcpy.management.GetRasterProperties(dem_path, "MINIMUM").getOutput(0))
        # ---- Hillshade --------------------------------------------------------------
        exaggeration = min(MAX_VERTICAL_EXAGGERATION, max(MIN_VERTICAL_EXAGGERATION,
                           MIN_VERTICAL_EXAGGERATION * RELIEF_REFERENCE_FT / max(dem_max, 1)))
        hillshade_path = out("hillshade_10m.tif")
        Hillshade(dem_path, 315, HILLSHADE_ALTITUDE, "NO_SHADOWS", 0.3048 * exaggeration).save(hillshade_path)
        #wetlands
        town_shape = subs.loc[[i]].to_crs(DEM_CRS)                      # (`town` is the folder name above)
        clip_shape = town_shape.buffer(100)
        bbox = tuple(town_shape.buffer(500).to_crs(4269).total_bounds)  # NHD layers are NAD83 degrees
        wl = get_wetlands(town_shape)
        wetland_shp = out("wetlands.shp")
        if len(wl):
            wl.to_file(wetland_shp)
        #water
        f = read_layer(gdb, "nhdflowline_nj", bbox)
        fl = f.merge(vaa_all, on="nhdplusid", how="inner")              # lines outside the network drop out
        wb = read_layer(gdb, "nhdwaterbody_nj", bbox)
        ar = read_layer(gdb, "nhdarea_nj", bbox)
        ar = ar[ar["ftype"] != 445]                                     # 445 = Sea/Ocean
        fl = fl.drop_duplicates("nhdplusid")
        fl = fl.to_crs(DEM_CRS).clip(clip_shape, keep_geom_type=True)
        fl["geometry"] = shapely.force_2d(fl.geometry.to_numpy())
        fl["NAME"] = fl["gnis_name"].fillna("")
        fl["STRM_ORD"] = fl["streamcalc"].astype(int)            
        streams = fl.dissolve(by=["NAME", "STRM_ORD"], as_index=False)            # one row per river and order
        streams["geometry"] = shapely.line_merge(streams.geometry.to_numpy())  # join touching segments
        streams = streams.explode(index_parts=False).reset_index(drop=True)
        streams["LEN_KM"] = streams.length / 1000
        streams["NAME_KM"] = streams.groupby("NAME")["LEN_KM"].transform("sum")  # whole river, for labels
        streams["LABEL"] = 0                                                      # 1 = the one piece that gets the name
        named = streams[streams["NAME"] != ""]
        streams.loc[named.groupby("NAME")["LEN_KM"].idxmax(), "LABEL"] = 1
        streams_shp = out("streams.shp")
        streams[["NAME", "STRM_ORD", "LEN_KM", "NAME_KM", "LABEL", "geometry"]].to_file(streams_shp)
        wb = wb.drop_duplicates("nhdplusid")
        wb = wb[wb["ftype"].isin([390, 436])]
        wb = wb.to_crs(DEM_CRS).clip(town_shape, keep_geom_type=True)  # nothing outside the town
        wb["geometry"] = shapely.force_2d(wb.geometry.to_numpy())
        wb["TYPE"] = wb["ftype"].map({390: "Lake/Pond", 436: "Reservoir"})
        wb["NAME"] = wb["gnis_name"].fillna("")
        wb["SQKM"] = wb.area / 1e6
        ar = ar.drop_duplicates("nhdplusid")
        if len(ar):
            ar = ar.to_crs(DEM_CRS).clip(clip_shape, keep_geom_type=True)
            ar["geometry"] = shapely.force_2d(ar.geometry.to_numpy())
            ar["TYPE"] = "River"
            ar["NAME"] = ar["gnis_name"].fillna("")
            ar["SQKM"] = ar.area / 1e6
            wb = gpd.GeoDataFrame(pd.concat([wb, ar], ignore_index=True), crs=DEM_CRS)
        wb = wb.reset_index(drop=True)
        wb["LABEL"] = 0                                                 # 1 = the one piece that gets the name
        named = wb[wb["NAME"] != ""]
        wb.loc[named.groupby("NAME")["SQKM"].idxmax(), "LABEL"] = 1     # biggest piece of each name
        wb_shp = out("waterbodies.shp")                                 # saved AFTER adding the rivers
        wb[["TYPE", "NAME", "SQKM", "LABEL", "geometry"]].to_file(wb_shp)
        #road
        roads_shp = out("roads.shp")
        roads_all.clip(town_shape, keep_geom_type=True).to_file(roads_shp)
        #arcgis layout
        print("Creating ArcGIS Pro project...")
        aprx_name = f"{row['NAMELSAD']}_map"
        aprx = arcpy.mp.CreateArcGISProject(town_dir, aprx_name)
        new_map = aprx.createMap(name="Elevation Map", map_type="MAP")
        for lyr in reversed(new_map.listLayers()):                              # drop the default basemap
            try:
                if lyr.isBasemapLayer:
                    new_map.removeLayer(lyr)
            except Exception:
                pass
        hs_layer   = add(hillshade_path, "Hillshade")
        dem_layer  = add(dem_path, "Elevation (ft)")
        wl_layer   = add(wetland_shp, "Wetlands") if len(wl) else None  
        l_layer    = add(wb_shp, "Water")     
        st_layer   = add(streams_shp, "Streams")
        rd_layer   = add(roads_shp, "Roads")
        # ---- Elevation and hillshade ------------------------------------------------
        sym = dem_layer.symbology
        sym.updateColorizer("RasterStretchColorizer")
        sym.colorizer.colorRamp = aprx.listColorRamps("Elevation #1")[0]
        sym.colorizer.stretchType = "MinimumMaximum"
        sym.colorizer.minLabel = f"{dem_min:,.0f} ft"
        sym.colorizer.maxLabel = f"{dem_max:,.0f} ft"                         
        dem_layer.symbology = sym
        sym = hs_layer.symbology
        sym.updateColorizer("RasterStretchColorizer")
        sym.colorizer.stretchType = "PercentClip"
        sym.colorizer.minPercent = sym.colorizer.maxPercent = HILLSHADE_CLIP_PERCENT
        hs_layer.symbology = sym
        hs_layer.transparency, dem_layer.transparency = 0, 45
        # ---- Streams: same water blue as the lakes, labels for longer named rivers ---
        sym = st_layer.symbology
        orders = sorted(streams["STRM_ORD"].unique())
        if len(orders) > 1:
            sym.updateRenderer("GraduatedSymbolsRenderer")
            r = sym.renderer
            r.classificationField = "STRM_ORD"
            r.breakCount = len(orders)
            for k, (brk, o) in enumerate(zip(r.classBreaks, orders)):
                brk.upperBound = o
                brk.label = f"Order {o}"
                brk.symbol.color = {"RGB": WATER_BLUE + [100]}
                brk.symbol.size = 0.5 + 1.2 * k / (len(orders) - 1)            # 0.5 pt up to 1.7 pt
        else:
            if sym.renderer.type != "SimpleRenderer":
                sym.updateRenderer("SimpleRenderer")
            sym.renderer.symbol.color = {"RGB": WATER_BLUE + [100]}
            sym.renderer.symbol.size = 0.8
        st_layer.symbology = sym
        st_layer.showLabels = True
        lbl_class = st_layer.listLabelClasses()[0]
        lbl_class.expression = '"<FNT size=\'6\'>" + $feature.Name + "</FNT>"'
        lbl_class.SQLQuery = "LABEL = 1"                     # one label per stream name
        sym = l_layer.symbology
        sym.renderer.symbol.color = {"RGB": WATER_BLUE + [100]}
        sym.renderer.symbol.outlineColor = {"RGB": [0, 0, 0, 0]}        # no outline
        sym.renderer.symbol.outlineWidth = 0
        l_layer.symbology = sym
        l_layer.showLabels = True
        lbl_class = l_layer.listLabelClasses()[0]
        lbl_class.expression = '"<FNT size=\'6\'>" + $feature.Name + "</FNT>"'
        lbl_class.SQLQuery = f"LABEL = 1 AND SQKM > {MIN_LAKE_KM2}"   # one label per name, only lakes > 0.05 km2
        sym = rd_layer.symbology
        sym.updateRenderer("UniqueValueRenderer")
        sym.renderer.fields = ["CLASS"]
        WIDTH = {"Highway": 1.5, "Major road": 0.9, "Local road": 0.4}
        for grp in sym.renderer.groups:
            for itm in grp.items:
                itm.symbol.color = {"RGB": [60, 60, 60, 100]}       # dark grey
                itm.symbol.size = WIDTH.get(itm.values[0][0], 0.4)
        rd_layer.symbology = sym
        if wl_layer:
            sym = wl_layer.symbology
            if sym.renderer.type != "SimpleRenderer":
                sym.updateRenderer("SimpleRenderer")
            sym.renderer.symbol.color = {"RGB": WETLAND_COLOR + [100]}
            sym.renderer.symbol.outlineColor = {"RGB": [0, 0, 0, 0]}
            wl_layer.symbology = sym

        aprx.save()
        m = aprx.listMaps()[0]
        lyt = aprx.createLayout(8.5, 11, "INCH", "Temp_Export_Layout")
        frame_geom = arcpy.Polygon(
            arcpy.Array([
                arcpy.Point(0.5, 0.5),
                arcpy.Point(0.5, 10.1),
                arcpy.Point(8.0, 10.1),
                arcpy.Point(8.0, 0.5),
            ])
        )
        mf = lyt.createMapFrame(frame_geom, m, "Main Map Frame")
        na_style = aprx.listStyleItems("ArcGIS 2D", "North_Arrow", "ArcGIS North 1")[0]
        north_arrow = lyt.createMapSurroundElement(
            geometry=arcpy.Point(7.35, 1.0),
            mapsurround_type="NORTH_ARROW",
            mapframe=mf,
            style_item=na_style,
            name="North Arrow"
        )
        north_arrow.elementHeight = 0.5
        sb_style = aprx.listStyleItems("ArcGIS 2D", "Scale_Bar", "Alternating Scale Bar 1")[0]
        scale_bar = lyt.createMapSurroundElement(
            geometry=arcpy.Point(2.0, 1.0),
            mapsurround_type="SCALE_BAR",
            mapframe=mf,
            style_item=sb_style,
            name="Scale Bar"
        )
        scale_bar.units = "Miles"
        scale_bar.unitLabel = "mi"
        scale_bar.elementWidth = 2.5
        legend = lyt.createMapSurroundElement(
            geometry=arcpy.Point(0.75, 9.85),
            mapsurround_type="LEGEND",
            mapframe=mf,
            name="Legend"
        )
        legend.title = ""  # Optional: leave blank so layer names sit cleanly at the top
        legend.elementWidth = 2.0
        layers_to_keep = ["Roads", "Water", "Wetlands", "Elevation (ft)"]
        for item in legend.items:
            item.visible = item.name in layers_to_keep
        title = aprx.createTextElement(
            container=lyt,
            geometry=arcpy.Point(4.25, 10.55),
            text_type="POINT",
            text="Township Elevation & Hydrography",  # Replace with your desired title
            text_size=18,
            font_family_name="Arial",
            font_style_name="Bold",
            name="Map Title"
        )
        title.setAnchor("Center_Point")
        title.elementPositionX = 4.25
        title.elementPositionY = 10.55
        lyt_cim = lyt.getDefinition("V3")
        for elm in lyt_cim.elements:
            if elm.name == "Scale Bar":
                elm.fittingStrategy = "AdjustDivisions"
                elm.division = 1.0
                elm.subdivisions = 1
            elif elm.name == "Legend":
                for item in elm.items:
                    if item.layer == "Roads":
                        item.showHeading = False  
                    elif item.layer == "Elevation (ft)":
                        item.showHeading = False  
        lyt.setDefinition(lyt_cim)
        lyt.exportToPDF(fr"{town_dir}\{town}.pdf", resolution=300)
        aprx.deleteItem(lyt)
    # ---- Clean up: release file locks, drop work/ -------------------------------
        del aprx
        arcpy.management.ClearWorkspaceCache()
        shutil.rmtree(work, ignore_errors=True)
