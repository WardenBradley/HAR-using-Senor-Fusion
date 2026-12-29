"""Offline comparison using original HAR feature extraction; no synthetic test data."""
import argparse, csv, json
from pathlib import Path
import numpy as np
import har_pipeline as b
from sklearn.ensemble import RandomForestClassifier, ExtraTreesClassifier
from sklearn.svm import SVC
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler
from sklearn.model_selection import LeaveOneGroupOut
from sklearn.metrics import accuracy_score, f1_score, confusion_matrix
from threadpoolctl import threadpool_limits

def augment(x,y,factor,seed):
    rng=np.random.default_rng(seed)
    scale=np.percentile(x,75,axis=0)-np.percentile(x,25,axis=0)
    return np.vstack([x]+[np.clip(x+rng.normal(0,.025,x.shape)*scale,x.min(0),x.max(0)) for _ in range(factor-1)]),np.tile(y,factor)

def model(name):
    if name=='rf': return RandomForestClassifier(n_estimators=200,random_state=42,n_jobs=2)
    if name=='extra': return ExtraTreesClassifier(n_estimators=200,random_state=42,n_jobs=2)
    return make_pipeline(StandardScaler(),SVC(C=3))

def main():
    p=argparse.ArgumentParser(); p.add_argument('--root',default='sessions'); p.add_argument('--out',default='results_v2'); p.add_argument('--window',type=float,default=2); p.add_argument('--hop',type=float,default=1); p.add_argument('--group-by',choices=['session','subject'],default='session'); p.add_argument('--factor',type=int,default=3); a=p.parse_args()
    if not 0<a.hop<=a.window or a.factor<1: p.error('Require 0 < hop <= window and factor >= 1')
    b.WIN_S,b.HOP_S=a.window,a.hop; b.BLOCKS['both']=(0,256); b.CSI_BLOCK='both'
    sessions=[s for path in sorted(Path(a.root).glob('*/meta.json')) for s in b.load_session(str(path.parent))]
    if not sessions: raise ValueError('No usable sessions')
    d=b.build_dataset(sessions); y=d['y']; groups=d[a.group_by]; labels=np.unique(y)
    configs=[('lltf','rf',1),('htltf','rf',1),('both','rf',1),('both','extra',1),('both','svm',1)]
    if a.factor>1: configs += [('both',m,a.factor) for m in ('rf','extra','svm')]
    preds={c:np.empty_like(y) for c in configs}
    with threadpool_limits(limits=1):
        for fold,(tr,te) in enumerate(LeaveOneGroupOut().split(y,y,groups)):
            if set(y[tr])!=set(labels): raise ValueError('Training fold missing activity')
            blocks=[]
            for lo,hi in [(0,64),(64,128)]:
                valid=np.vstack([d['csi_amp'][i][:,lo:hi] for i in tr]).mean(0)>.5
                if valid.sum()<b.N_GROUPS: raise ValueError('Too few usable subcarriers')
                blocks.append(np.array([b.csi_features(v[:,lo:hi],r,valid,t) for v,r,t in zip(d['csi_amp'],d['csi_rssi'],d['csi_t'])]))
            for c in configs:
                mode,m,f=c; z=np.hstack([d['mic'],d['radar'],*(blocks if mode=='both' else [blocks[0 if mode=='lltf' else 1]])]); xt,yt=augment(z[tr],y[tr],f,42+fold); clf=model(m); clf.fit(xt,yt); preds[c][te]=clf.predict(z[te])
            print('Completed fold',fold+1,flush=True)
    out=Path(a.out); out.mkdir(parents=True,exist_ok=True); rows=[]; matrices={}
    for c,pred in preds.items():
        row=dict(block=c[0],model=c[1],factor=c[2],accuracy=float(accuracy_score(y,pred)),macro_f1=float(f1_score(y,pred,average='macro'))); rows.append(row); matrices[str(c)]=confusion_matrix(y,pred,labels=labels).tolist(); print(row)
    with (out/'comparison.csv').open('w',newline='') as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0])); w.writeheader(); w.writerows(rows)
    (out/'report.json').write_text(json.dumps(dict(windows=len(y),groups=len(set(groups)),group_by=a.group_by,window=a.window,hop=a.hop,labels=labels.tolist(),results=rows,confusion_matrices=matrices,warning='Exploratory comparison on reused folds; best score needs fresh independent validation.'),indent=2))
if __name__=='__main__': main()
