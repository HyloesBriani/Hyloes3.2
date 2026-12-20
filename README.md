# GeoForge GIS 0.3

GeoForge is a local-first geospatial workbench built with FastAPI, GeoPandas, Rasterio, Leaflet and Cesium. Version 0.3 extends the 0.2 spatial-analysis platform with cadastral survey adjustment and a broader remote-sensing toolbox.

## Main capabilities

### Web mapping and GIS
- Interactive Leaflet 2D map with street, satellite and terrain basemaps.
- Cesium 3D globe workspace.
- Import GeoTIFF, GeoJSON, zipped Shapefile and GeoPackage.
- Layer metadata, raster/vector statistics, map preview and output downloads.
- Vector buffer, dissolve, reprojection, area/length, clip, intersection, union and spatial join.
- Raster clip, reclassification, slope, aspect, hillshade and zonal statistics.
- Exports: GeoTIFF, Cloud Optimized GeoTIFF when GDAL supports it, GeoJSON, GeoPackage, Shapefile ZIP and CSV.

### Cadastral surveying and adjustment theory
- **Closed traverse adjustment (Bowditch/compass rule):** balances easting and northing misclosure in proportion to traverse-leg length; reports linear misclosure, relative precision, adjusted coordinates, parcel area and adjusted parcel GeoJSON.
- **Weighted least-squares network adjustment:** nonlinear Gauss-Newton solution for distance, azimuth, easting and northing observations; supports fixed control points, observation standard deviations, residuals, degrees of freedom and coordinate standard errors.
- **Parcel geometry QA:** checks polygon validity, invalidity reason, area and perimeter, then exports a CSV report.

Traverse input uses distances in the units of the supplied projected CRS and bearings in degrees clockwise from grid north. Use a suitable local projected CRS in metres, not geographic longitude/latitude coordinates. The traverse endpoint expects a closed traverse whose final leg destination is `START`.

Least-squares observation examples:
```json
{"type":"distance","from":"A","to":"B","value":100.02,"sigma":0.02}
{"type":"azimuth","from":"A","to":"B","value":90,"sigma":0.02}
{"type":"easting","point":"B","value":500100.02,"sigma":0.01}
{"type":"northing","point":"B","value":100000.01,"sigma":0.01}
```
Azimuth values and their sigma are in degrees. Distance and coordinate values use the units of the projected CRS. Fixed points are treated as exact constraints in this implementation. For production cadastral/legal use, have survey control, observation models, datum realization, stochastic assumptions and tolerances independently reviewed by a licensed surveyor.

### Advanced remote sensing
- NDVI, NDWI, NDBI, SAVI and EVI spectral indices with configurable band mapping.
- First principal component analysis (PCA) from a multiband raster.
- Unsupervised k-means image classification (2–12 classes).
- Two-date band change detection for rasters already aligned to the same CRS, dimensions and pixel grid.
- DEM slope, aspect and hillshade, raster clipping and reclassification.
- Zonal statistics by polygon.

Band numbers depend on the source sensor and product. Configure bands for the actual Sentinel-2, Landsat or other imagery product. For surface-reflectance products, apply the provider's scale factors and offsets before index calculations where required. The application does not automatically perform atmospheric correction or cloud masking.

## Run locally

Requirements: Python 3.11 recommended, GDAL-compatible Rasterio/GeoPandas wheels, and a modern browser with internet access for CDN-hosted map libraries and basemaps.

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Open http://localhost:8000. API docs are at http://localhost:8000/docs.

## Docker

```bash
docker compose up --build
```

Persistent uploads and outputs are stored in `./workspace` through the compose volume.

## API endpoints added in 0.3

- `POST /api/survey/traverse-adjustment`
- `POST /api/survey/least-squares`
- `POST /api/survey/parcel-quality/{layer_id}`

The existing layer, upload, analysis, zonal-statistics and download endpoints remain available.

## Important operational notes

- This is a local development platform, not a hardened multi-user production deployment. Add authentication/authorization, audit logging, per-user workspaces, quotas, malware scanning, HTTPS, background job workers and object storage before public deployment.
- Large satellite scenes can be memory-intensive. Use tiled COGs, windowed processing and asynchronous jobs for production-scale datasets.
- Change detection currently requires rasters on an identical grid. Reproject and resample both dates to a common grid before running it.
- Results are analytical outputs, not legal cadastral determinations. Verify survey results against applicable national standards and authoritative control.
