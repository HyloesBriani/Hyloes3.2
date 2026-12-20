from __future__ import annotations
import io, json, os, uuid, zipfile, tempfile
from pathlib import Path
from typing import Any
import numpy as np
import rasterio
from rasterio.mask import mask as raster_mask
from rasterio.enums import Resampling
from scipy.ndimage import sobel
from scipy.cluster.vq import kmeans2, whiten
import geopandas as gpd
import pandas as pd
from fastapi import FastAPI, UploadFile, File, HTTPException
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from PIL import Image

BASE = Path(os.getenv("WORKSPACE", "./workspace")).resolve()
UP, OUT = BASE / "uploads", BASE / "outputs"
UP.mkdir(parents=True, exist_ok=True); OUT.mkdir(parents=True, exist_ok=True)
MAX_MB = int(os.getenv("MAX_UPLOAD_MB", "250"))
app = FastAPI(title="GeoForge GIS", version="0.3.0")
app.mount("/static", StaticFiles(directory=Path(__file__).parent / "static"), name="static")

class Analysis(BaseModel):
    operation: str
    distance: float = Field(100, gt=0)
    crs: str = "EPSG:4326"
    by: str | None = None
    red_band: int = 3
    nir_band: int = 4
    z_factor: float = 1.0
    azimuth: float = 315
    altitude: float = 45
    mask_layer: str | None = None
    threshold: float = 0.3
    predicate: str = "intersects"
    overlay_layer: str | None = None
    second_raster: str | None = None
    green_band: int = 2
    blue_band: int = 1
    swir_band: int = 5
    savi_l: float = 0.5
    clusters: int = Field(5, ge=2, le=12)

def find_layer(lid: str) -> Path:
    matches = list(UP.glob(f"{lid}__*"))
    if not matches: raise HTTPException(404, "Layer not found")
    return matches[0]

def is_raster(p: Path) -> bool: return p.suffix.lower() in {".tif", ".tiff"}
def read_vector(p: Path) -> gpd.GeoDataFrame:
    if p.suffix.lower() == ".zip": return gpd.read_file(f"zip://{p}")
    return gpd.read_file(p)

def layer_info(p: Path, lid: str) -> dict[str, Any]:
    if is_raster(p):
        with rasterio.open(p) as d:
            b=d.bounds
            return {"id":lid,"name":p.name.split("__",1)[-1],"kind":"raster","crs":str(d.crs) if d.crs else None,
                    "bounds":[b.left,b.bottom,b.right,b.top],"width":d.width,"height":d.height,"bands":d.count,
                    "dtype":d.dtypes[0],"nodata":d.nodata,"resolution":[abs(d.transform.a),abs(d.transform.e)]}
    g=read_vector(p); bounds=g.to_crs(4326).total_bounds if g.crs else g.total_bounds
    return {"id":lid,"name":p.name.split("__",1)[-1],"kind":"vector","crs":str(g.crs) if g.crs else None,
            "bounds":bounds.tolist(),"features":len(g),"geometry_types":list(map(str,g.geom_type.unique())),
            "fields":[str(c) for c in g.columns if c!="geometry"]}

def new_output(lid: str, op: str, ext: str) -> Path:
    return OUT / f"{lid}_{op}_{uuid.uuid4().hex[:6]}{ext}"

def write_vector_formats(g: gpd.GeoDataFrame, lid: str, op: str) -> list[dict]:
    made=[]
    geo=new_output(lid,op,".geojson"); g.to_file(geo,driver="GeoJSON"); made.append(geo)
    gpkg=new_output(lid,op,".gpkg"); g.to_file(gpkg,layer="result",driver="GPKG"); made.append(gpkg)
    shp=new_output(lid,op,"_shapefile.zip")
    with tempfile.TemporaryDirectory() as td:
        folder=Path(td)/"shape"; folder.mkdir()
        g.to_file(folder/"result.shp",driver="ESRI Shapefile",encoding="UTF-8")
        with zipfile.ZipFile(shp,"w",zipfile.ZIP_DEFLATED) as z:
            for f in folder.iterdir(): z.write(f,f.name)
    made.append(shp)
    return [{"name":p.name,"url":f"/api/download/{p.name}","format":p.suffix.lstrip(".")} for p in made]

def write_raster(arr, profile, lid, op):
    profile=profile.copy(); profile.pop("blockxsize",None); profile.pop("blockysize",None); profile.update(driver="GTiff",dtype="float32",count=1,nodata=-9999,compress="deflate",tiled=False)
    dest=new_output(lid,op,".tif")
    with rasterio.open(dest,"w",**profile) as d: d.write(np.where(np.isfinite(arr),arr,-9999).astype("float32"),1)
    made=[{"name":dest.name,"url":f"/api/download/{dest.name}","format":"GeoTIFF"}]
    # Create a cloud-optimized GeoTIFF when supported by the installed GDAL.
    cog=new_output(lid,op,"_cog.tif")
    try:
        from rasterio.shutil import copy as rio_copy
        rio_copy(dest,cog,driver="COG",compress="DEFLATE",overview_resampling="AVERAGE")
        made.append({"name":cog.name,"url":f"/api/download/{cog.name}","format":"COG"})
    except Exception:
        cog.unlink(missing_ok=True)
    return made

@app.get("/")
def home(): return FileResponse(Path(__file__).parent/"static"/"index.html")
@app.get("/api/health")
def health(): return {"status":"ok","app":"GeoForge GIS","version":"0.3.0","max_upload_mb":MAX_MB}
@app.get("/api/layers")
def layers():
    out=[]
    for p in UP.iterdir():
        if p.is_file() and "__" in p.name:
            try: out.append(layer_info(p,p.name.split("__",1)[0]))
            except Exception: pass
    return out
@app.post("/api/upload")
async def upload(file: UploadFile=File(...)):
    name=Path(file.filename or "data").name.replace(" ","_"); ext=Path(name).suffix.lower()
    if ext not in {".tif",".tiff",".geojson",".json",".zip",".gpkg",".shp"}: raise HTTPException(400,"Supported: GeoTIFF, GeoJSON, zipped Shapefile, GeoPackage, SHP")
    raw=await file.read()
    if len(raw)>MAX_MB*1024*1024: raise HTTPException(413,f"File exceeds {MAX_MB} MB")
    lid=uuid.uuid4().hex[:10]; dest=UP/f"{lid}__{name}"; dest.write_bytes(raw)
    try: return layer_info(dest,lid)
    except Exception as e: dest.unlink(missing_ok=True); raise HTTPException(400,f"Cannot read geospatial file: {e}")

@app.get("/api/layers/{lid}/preview")
def preview(lid: str):
    p=find_layer(lid)
    if not is_raster(p):
        g=read_vector(p)
        if g.crs: g=g.to_crs(4326)
        return JSONResponse(json.loads(g.to_json()))
    with rasterio.open(p) as d:
        scale=min(1,1000/max(d.width,d.height)); w=max(1,int(d.width*scale)); h=max(1,int(d.height*scale))
        a=d.read(1,out_shape=(h,w),masked=True); vals=a.compressed()
        lo,hi=np.percentile(vals,[2,98]) if vals.size else (0,1)
        gray=(np.clip((a.filled(lo)-lo)/(hi-lo if hi>lo else 1),0,1)*255).astype("uint8")
        buf=io.BytesIO(); Image.fromarray(gray).save(buf,format="PNG")
        bounds=[d.bounds.left,d.bounds.bottom,d.bounds.right,d.bounds.top]
        return Response(buf.getvalue(),media_type="image/png",headers={"X-Raster-Bounds":json.dumps(bounds),"X-Raster-Crs":str(d.crs or "")})

@app.get("/api/layers/{lid}/statistics")
def statistics(lid: str):
    p=find_layer(lid)
    if is_raster(p):
        with rasterio.open(p) as d:
            stats=[]
            for i in range(1,d.count+1):
                a=d.read(i,masked=True).compressed()
                stats.append({"band":i,"min":float(np.nanmin(a)) if a.size else None,"max":float(np.nanmax(a)) if a.size else None,
                              "mean":float(np.nanmean(a)) if a.size else None,"std":float(np.nanstd(a)) if a.size else None})
            return {"kind":"raster","bands":stats}
    g=read_vector(p)
    numeric=g.select_dtypes(include="number").describe().replace({np.nan:None}).to_dict()
    return {"kind":"vector","feature_count":len(g),"geometry_types":g.geom_type.value_counts().to_dict(),"numeric_fields":numeric}

@app.post("/api/analyze/{lid}")
def analyze(lid: str, j: Analysis):
    p=find_layer(lid); op=j.operation.lower().strip()
    try:
        if is_raster(p):
            with rasterio.open(p) as d:
                profile=d.profile.copy()
                if op=="ndvi":
                    if min(j.red_band,j.nir_band)<1 or max(j.red_band,j.nir_band)>d.count: raise ValueError("Band number outside raster band count")
                    red=d.read(j.red_band).astype("float32"); nir=d.read(j.nir_band).astype("float32"); den=nir+red
                    arr=np.divide(nir-red,den,out=np.zeros_like(den),where=den!=0).clip(-1,1)
                elif op in {"slope","aspect","hillshade"}:
                    z=d.read(1).astype("float32")*j.z_factor
                    gx=sobel(z,axis=1,mode="nearest")/(8*abs(d.transform.a)); gy=sobel(z,axis=0,mode="nearest")/(8*abs(d.transform.e))
                    slope=np.arctan(np.hypot(gx,gy))
                    if op=="slope": arr=np.degrees(slope)
                    elif op=="aspect": arr=(np.degrees(np.arctan2(-gx,gy))+360)%360
                    else:
                        az=np.radians(j.azimuth); alt=np.radians(j.altitude); asp=np.arctan2(-gx,gy)
                        arr=np.clip(np.sin(alt)*np.cos(slope)+np.cos(alt)*np.sin(slope)*np.cos(az-asp),0,1)
                elif op=="reclassify":
                    a=d.read(1).astype("float32"); arr=np.where(a>=j.threshold,1,0).astype("float32")
                elif op=="clip_raster":
                    if not j.mask_layer: raise ValueError("Choose a vector mask layer")
                    mask_g=read_vector(find_layer(j.mask_layer))
                    if not mask_g.crs: raise ValueError("Mask layer has no CRS")
                    mask_g=mask_g.to_crs(d.crs)
                    data, transform=raster_mask(d,mask_g.geometry, crop=True, filled=True, nodata=-9999)
                    profile.update(height=data.shape[1],width=data.shape[2],transform=transform)
                    arr=data[0].astype("float32")
                elif op in {"ndwi", "ndbi", "savi", "evi"}:
                    bands={"red":j.red_band,"nir":j.nir_band,"green":j.green_band,"blue":j.blue_band,"swir":j.swir_band}
                    needed={"ndwi":["green","nir"],"ndbi":["swir","nir"],"savi":["nir","red"],"evi":["nir","red","blue"]}[op]
                    if any(bands[k]<1 or bands[k]>d.count for k in needed): raise ValueError(f"Required bands {needed} exceed raster band count {d.count}")
                    a={k:d.read(bands[k]).astype("float32") for k in needed}
                    if op=="ndwi": num,den=a["green"]-a["nir"],a["green"]+a["nir"]
                    elif op=="ndbi": num,den=a["swir"]-a["nir"],a["swir"]+a["nir"]
                    elif op=="savi": num,den=(1+j.savi_l)*(a["nir"]-a["red"]),a["nir"]+a["red"]+j.savi_l
                    else: num,den=2.5*(a["nir"]-a["red"]),a["nir"]+6*a["red"]-7.5*a["blue"]+1
                    arr=np.divide(num,den,out=np.zeros_like(num),where=np.abs(den)>1e-8)
                elif op=="pca":
                    if d.count<2: raise ValueError("PCA requires at least two raster bands")
                    cube=d.read().astype("float32"); pixels=cube.reshape(d.count,-1).T
                    valid=np.all(np.isfinite(pixels),axis=1); sample=pixels[valid]
                    if sample.shape[0]<2: raise ValueError("Not enough valid pixels for PCA")
                    mean=sample.mean(axis=0); centered=sample-mean
                    _,_,vt=np.linalg.svd(centered,full_matrices=False)
                    component=(pixels-mean)@vt[0]
                    arr=component.reshape(d.height,d.width).astype("float32")
                elif op=="unsupervised_classification":
                    if d.count<2: raise ValueError("Classification requires at least two bands")
                    cube=d.read().astype("float32"); pixels=cube.reshape(d.count,-1).T
                    valid=np.all(np.isfinite(pixels),axis=1)
                    sample=pixels[valid]
                    if sample.shape[0]<j.clusters: raise ValueError("Not enough valid pixels for requested classes")
                    rng=np.random.default_rng(42)
                    if len(sample)>100000: sample=sample[rng.choice(len(sample),100000,replace=False)]
                    unique=np.unique(sample,axis=0); n_classes=min(j.clusters,len(unique))
                    if n_classes==1: labels=np.zeros(int(valid.sum()),dtype=int)
                    else:
                        centers,_=kmeans2(sample,n_classes,minit="++",iter=30,seed=42)
                        _,labels=kmeans2(pixels[valid],centers,minit="matrix",iter=1)
                    flat=np.full(pixels.shape[0],-9999,dtype="float32"); flat[valid]=labels.astype("float32")+1
                    arr=flat.reshape(d.height,d.width)
                elif op=="change_detection":
                    if not j.second_raster: raise ValueError("Choose the second date raster")
                    p2=find_layer(j.second_raster)
                    with rasterio.open(p2) as d2:
                        if d2.crs!=d.crs or d2.width!=d.width or d2.height!=d.height or d2.transform!=d.transform:
                            raise ValueError("Rasters must have matching CRS, dimensions and pixel grid. Reproject/resample first.")
                        if j.red_band>d.count or j.red_band>d2.count: raise ValueError("Selected band is not present in both rasters")
                        arr=d2.read(j.red_band).astype("float32")-d.read(j.red_band).astype("float32")
                else: raise ValueError("Unsupported raster operation")
                outputs=write_raster(arr,profile,lid,op)
            return {"operation":op,"outputs":outputs,"message":"Raster processing completed"}
        g=read_vector(p)
        if op=="buffer":
            if not g.crs: raise ValueError("Vector data needs a CRS")
            metric=g.to_crs(g.estimate_utm_crs()) if g.crs.is_geographic else g.copy()
            result=metric.copy(); result.geometry=metric.geometry.buffer(j.distance); result=result.to_crs(g.crs)
        elif op=="reproject": result=g.to_crs(j.crs)
        elif op=="dissolve": result=g.dissolve(by=j.by) if j.by and j.by in g.columns else g.dissolve()
        elif op=="area_length":
            if not g.crs: raise ValueError("Vector data needs a CRS")
            metric=g.to_crs(g.estimate_utm_crs()) if g.crs.is_geographic else g.copy()
            result=g.copy(); result["area_m2"]=metric.area.values; result["length_m"]=metric.length.values
        elif op=="clip":
            if not j.mask_layer: raise ValueError("Choose a polygon mask layer")
            mask_g=read_vector(find_layer(j.mask_layer))
            if not g.crs or not mask_g.crs: raise ValueError("Both layers need a CRS")
            result=gpd.clip(g,mask_g.to_crs(g.crs))
        elif op in {"intersection","union"}:
            if not j.overlay_layer: raise ValueError("Choose a second vector layer")
            other=read_vector(find_layer(j.overlay_layer))
            if not g.crs or not other.crs: raise ValueError("Both layers need a CRS")
            other=other.to_crs(g.crs)
            result=gpd.overlay(g,other,how=op,keep_geom_type=False)
        elif op=="spatial_join":
            if not j.overlay_layer: raise ValueError("Choose a second vector layer")
            other=read_vector(find_layer(j.overlay_layer)).to_crs(g.crs)
            result=gpd.sjoin(g,other,how="left",predicate=j.predicate)
        else: raise ValueError("Vector tools: buffer, reproject, dissolve, area_length, clip, intersection, union, spatial_join")
        outputs=write_vector_formats(result,lid,op)
        return {"operation":op,"outputs":outputs,"message":"Vector processing completed","features":len(result)}
    except Exception as e:
        raise HTTPException(400,str(e))

@app.post("/api/zonal-stats/{raster_id}/{vector_id}")
def zonal_stats(raster_id: str, vector_id: str):
    rp=find_layer(raster_id); vp=find_layer(vector_id)
    if not is_raster(rp): raise HTTPException(400,"First layer must be a raster")
    zones=read_vector(vp)
    if zones.crs is None: raise HTTPException(400,"Zone layer needs a CRS")
    records=[]
    with rasterio.open(rp) as ds:
        zones=zones.to_crs(ds.crs)
        for idx,row in zones.iterrows():
            geom=[row.geometry]
            try:
                a,_=raster_mask(ds,geom,crop=True,filled=False)
                vals=a[0].compressed()
                vals=vals[np.isfinite(vals)]
                records.append({"feature_id":str(idx),"count":int(vals.size),
                    "min":float(vals.min()) if vals.size else None,"max":float(vals.max()) if vals.size else None,
                    "mean":float(vals.mean()) if vals.size else None,"sum":float(vals.sum()) if vals.size else None})
            except Exception:
                records.append({"feature_id":str(idx),"count":0,"min":None,"max":None,"mean":None,"sum":None})
    df=pd.DataFrame(records); dest=new_output(raster_id,"zonal_stats",".csv"); df.to_csv(dest,index=False)
    return {"output":dest.name,"download":f"/api/download/{dest.name}","rows":len(df)}

@app.get("/api/outputs")
def outputs():
    return [{"name":p.name,"url":f"/api/download/{p.name}","size":p.stat().st_size} for p in sorted(OUT.iterdir(),key=lambda x:x.stat().st_mtime,reverse=True) if p.is_file()]
@app.get("/api/download/{filename}")
def download(filename: str):
    p=OUT/Path(filename).name
    if not p.exists() or not p.is_file(): raise HTTPException(404,"Output not found")
    return FileResponse(p,filename=p.name)


# ---------------------------------------------------------------------------
# Cadastral survey adjustment tools
# ---------------------------------------------------------------------------
class TraverseRequest(BaseModel):
    parcel_id: str = "PARCEL-001"
    crs: str = "EPSG:32737"
    start_easting: float
    start_northing: float
    stations: list[dict[str, Any]] = Field(min_length=3)

class NetworkAdjustmentRequest(BaseModel):
    points: dict[str, list[float]]
    observations: list[dict[str, Any]] = Field(min_length=1)
    fixed_points: list[str] = []
    max_iterations: int = Field(30, ge=1, le=100)

@app.post("/api/survey/traverse-adjustment")
def traverse_adjustment(j: TraverseRequest):
    """Bowditch (compass-rule) adjustment of a closed parcel traverse.
    Each station entry: {to, distance, bearing_deg, sigma_distance?}.
    Bearing is clockwise from grid north; distances are in CRS units (normally metres).
    """
    try:
        if len(j.stations)<3: raise ValueError("A parcel traverse needs at least three legs")
        if str(j.stations[-1].get("to", "")).upper()!="START": raise ValueError("For a closed parcel traverse, set the final leg destination to START")
        legs=[]; raw=[]; current="START"
        for i,st in enumerate(j.stations):
            name=str(st.get("to",f"P{i+1}")); length=float(st["distance"]); bearing=float(st["bearing_deg"])
            if length<=0: raise ValueError("Traverse distances must be positive")
            rad=np.radians(bearing); de=length*np.sin(rad); dn=length*np.cos(rad)
            legs.append({"from":current,"to":name,"distance":length,"bearing_deg":bearing,"de":de,"dn":dn})
            raw.append([de,dn]); current=name
        raw=np.asarray(raw,dtype=float); lengths=np.array([x["distance"] for x in legs])
        closure=raw.sum(axis=0); linear=float(np.hypot(*closure)); linear=0.0 if linear<1e-8 else linear; perimeter=float(lengths.sum())
        ratio=(perimeter/linear) if linear>0 else float("inf")
        corrections=-closure*(lengths/perimeter)[:,None]
        adjusted=raw+corrections
        coords=[[float(j.start_easting),float(j.start_northing)]]
        for de,dn in adjusted:
            coords.append([coords[-1][0]+float(de),coords[-1][1]+float(dn)])
        # For a closed parcel, final coordinate is snapped to the start after distributing the closure.
        coords[-1]=coords[0].copy()
        ring=coords[:-1]+[coords[0]]
        area=abs(sum(ring[i][0]*ring[i+1][1]-ring[i+1][0]*ring[i][1] for i in range(len(ring)-1)))/2
        result_legs=[]
        for i,leg in enumerate(legs):
            result_legs.append({**leg,"correction_e":float(corrections[i,0]),"correction_n":float(corrections[i,1]),
                                "adjusted_de":float(adjusted[i,0]),"adjusted_dn":float(adjusted[i,1])})
        report={"parcel_id":j.parcel_id,"crs":j.crs,"method":"Bowditch / compass rule","perimeter":perimeter,
                "misclosure_e":float(closure[0]),"misclosure_n":float(closure[1]),"linear_misclosure":linear,
                "relative_precision":"1:∞" if linear==0 else f"1:{ratio:.0f}","area_square_crs_units":area,
                "adjusted_coordinates":[{"point":name,"easting":xy[0],"northing":xy[1]} for name,xy in zip(["START"]+[str(st["to"]) for st in j.stations[:-1]],coords[:-1])],
                "legs":result_legs}
        dest=new_output("survey","traverse_adjustment",".json"); dest.write_text(json.dumps(report,indent=2))
        gj={"type":"FeatureCollection","name":j.parcel_id,"crs":{"type":"name","properties":{"name":j.crs}},
            "features":[{"type":"Feature","properties":{"parcel_id":j.parcel_id,"area":area,"closure":linear,"precision":report["relative_precision"]},
                          "geometry":{"type":"Polygon","coordinates":[ring]}}]}
        geo=new_output("survey","adjusted_parcel",".geojson"); geo.write_text(json.dumps(gj))
        return {**report,"outputs":[{"name":dest.name,"url":f"/api/download/{dest.name}","format":"JSON report"},
                                     {"name":geo.name,"url":f"/api/download/{geo.name}","format":"GeoJSON parcel"}]}
    except Exception as e: raise HTTPException(400,str(e))

@app.post("/api/survey/least-squares")
def least_squares_adjustment(j: NetworkAdjustmentRequest):
    """2D nonlinear weighted least-squares adjustment for distance, azimuth, E and N observations.
    Angles are supplied in degrees clockwise from north; sigmas are standard deviations.
    """
    try:
        names=list(j.points); fixed=set(j.fixed_points)
        if not names or any(n not in j.points for n in fixed): raise ValueError("Check point names and fixed point list")
        if any(len(v)!=2 for v in j.points.values()): raise ValueError("Each approximate point needs [easting, northing]")
        free=[n for n in names if n not in fixed]; index={n:i for i,n in enumerate(free)}
        if not free: raise ValueError("At least one point must be adjustable")
        x0=np.array([v for n in free for v in j.points[n]],dtype=float)
        def coords(x,n): return np.array(j.points[n],dtype=float) if n in fixed else x[2*index[n]:2*index[n]+2]
        def predict(obs,x):
            typ=obs["type"].lower(); a=obs.get("from"); b=obs.get("to"); point=obs.get("point")
            if typ=="distance": return float(np.linalg.norm(coords(x,b)-coords(x,a)))
            if typ=="azimuth":
                d=coords(x,b)-coords(x,a); return float(np.degrees(np.arctan2(d[0],d[1]))%360)
            if typ in {"easting","northing"}:
                return float(coords(x,point)[0 if typ=="easting" else 1])
            raise ValueError(f"Unsupported observation type: {typ}")
        def residual_value(obs,x):
            r=float(obs["value"])-predict(obs,x)
            if obs["type"].lower()=="azimuth": r=(r+180)%360-180
            return r
        for o in j.observations:
            if o.get("type","").lower() in {"distance","azimuth"}:
                if o.get("from") not in names or o.get("to") not in names: raise ValueError("Observation references an unknown point")
            elif o.get("point") not in names: raise ValueError("Coordinate observation references an unknown point")
            sigma=float(o.get("sigma",1))
            if sigma<=0: raise ValueError("Observation sigma must be greater than zero")
        x=x0.copy(); converged=False
        for iteration in range(j.max_iterations):
            v=np.array([residual_value(o,x) for o in j.observations],dtype=float)
            A=np.zeros((len(j.observations),len(x)))
            for k in range(len(x)):
                step=0.001 if k%2==0 else 0.001
                xp=x.copy(); xp[k]+=step
                for r,o in enumerate(j.observations):
                    delta=predict(o,xp)-predict(o,x)
                    if o["type"].lower()=="azimuth": delta=(delta+180)%360-180
                    A[r,k]=delta/step
            sig=np.array([float(o.get("sigma",1)) for o in j.observations])
            W=1/(sig**2); N=A.T@(W[:,None]*A); rhs=A.T@(W*v)
            if np.linalg.matrix_rank(N)<N.shape[0]: raise ValueError("Network is rank deficient. Add control points or independent observations.")
            dx=np.linalg.solve(N,rhs); x=x+dx
            if np.linalg.norm(dx)<1e-7: converged=True; break
        v=np.array([residual_value(o,x) for o in j.observations]); A=np.zeros((len(j.observations),len(x)))
        for k in range(len(x)):
            xp=x.copy(); xp[k]+=0.001
            for r,o in enumerate(j.observations):
                delta=predict(o,xp)-predict(o,x)
                if o["type"].lower()=="azimuth": delta=(delta+180)%360-180
                A[r,k]=delta/0.001
        sig=np.array([float(o.get("sigma",1)) for o in j.observations]); W=1/(sig**2)
        N=A.T@(W[:,None]*A); Qxx=np.linalg.inv(N); dof=len(v)-len(x)
        weighted_ss=float(np.sum(W*v*v)); variance=weighted_ss/dof if dof>0 else None
        covariance=Qxx*variance if variance is not None else None
        adjusted={n:[float(coords(x,n)[0]),float(coords(x,n)[1])] for n in names}
        standard_errors={n:([0.0,0.0] if n in fixed else [float(np.sqrt(max(covariance[2*index[n]+q,2*index[n]+q],0))) if covariance is not None else None for q in range(2)]) for n in names}
        residuals=[]
        for o,r in zip(j.observations,v): residuals.append({"type":o["type"],"from":o.get("from"),"to":o.get("to"),"point":o.get("point"),"observed":float(o["value"]),"residual":float(r),"sigma":float(o.get("sigma",1))})
        report={"method":"Weighted nonlinear least squares (Gauss-Newton)","iterations":iteration+1,"converged":converged,
                "observations":len(v),"unknowns":len(x),"degrees_of_freedom":dof,"weighted_sum_squares":weighted_ss,
                "a_posteriori_variance_factor":variance,"adjusted_coordinates":adjusted,"standard_errors":standard_errors,"residuals":residuals}
        dest=new_output("survey","least_squares",".json"); dest.write_text(json.dumps(report,indent=2))
        report["outputs"]=[{"name":dest.name,"url":f"/api/download/{dest.name}","format":"JSON adjustment report"}]
        return report
    except Exception as e: raise HTTPException(400,str(e))

@app.post("/api/survey/parcel-quality/{lid}")
def parcel_quality(lid: str):
    p=find_layer(lid)
    if is_raster(p): raise HTTPException(400,"Parcel quality check requires vector polygons")
    g=read_vector(p)
    if g.crs is None: raise HTTPException(400,"Parcel layer requires a CRS")
    metric=g.to_crs(g.estimate_utm_crs()) if g.crs.is_geographic else g
    records=[]
    for i,row in g.iterrows():
        geom=row.geometry; mg=metric.geometry.iloc[list(g.index).index(i)]
        records.append({"feature_id":str(i),"valid":bool(geom.is_valid),"validity_reason":str(__import__('shapely').is_valid_reason(geom)),
                        "area_m2":float(mg.area),"perimeter_m":float(mg.length),"empty":bool(geom.is_empty)})
    dest=new_output(lid,"parcel_quality",".csv"); pd.DataFrame(records).to_csv(dest,index=False)
    return {"checked":len(records),"invalid":sum(not r["valid"] for r in records),"results":records,
            "output":{"name":dest.name,"url":f"/api/download/{dest.name}"}}
