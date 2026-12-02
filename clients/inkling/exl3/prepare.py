from pathlib import Path
from safetensors import safe_open
from safetensors.torch import save_file
import json,torch
torch.set_num_threads(4)
src=Path('grant').resolve()
out=Path('cuda-model')
out.mkdir(exist_ok=True)
draft=out/'dflash2'
draft.mkdir(exist_ok=True)
for p in list(src.glob('*.json'))+list(src.glob('*.jinja'))+list(src.glob('exl3-layer-*.safetensors'))+[src/'tiktoken',src/'dense-00002.safetensors']:
    if p.name=='model.safetensors.index.json':continue
    dest=out/p.name
    if not dest.exists():dest.symlink_to(p)
lut=torch.tensor([0,.5,1,1.5,2,3,4,6,0,-.5,-1,-1.5,-2,-3,-4,-6])
for p,dest in [(src/'dense-00001.safetensors',out/'dense-text.safetensors'),(src/'dflash2/model.safetensors',draft/'model.safetensors')]:
    if dest.exists():continue
    tensors={}
    with safe_open(p,framework='pt') as f:
        for k in f.keys():
            if k.endswith(('.weight_scale_inv','.weight_scale','.weight_scale_2')):continue
            w=f.get_tensor(k)
            if k+'_scale_inv' in f.keys():
                scale=f.get_tensor(k+'_scale_inv').float()
                # Row or 128-row quantization, both with 128-column blocks.
                rows=1 if scale.shape[0]==w.shape[0] else 128
                result=torch.empty(w.shape,dtype=torch.float16)
                for a in range(0,len(w),256):
                    b=min(a+256,len(w))
                    scales=scale[a//rows:(b+rows-1)//rows].repeat_interleave(rows,0)[:b-a].repeat_interleave(128,1)[:,:w.shape[1]]
                    result[a:b]=(w[a:b].float()*scales).half()
                w=result
            elif k+'_scale_2' in f.keys():
                local=f.get_tensor(k+'_scale').float()
                glob=f.get_tensor(k+'_scale_2').item()
                packed=torch.stack((w&15,w>>4),dim=-1).reshape(w.shape[0],-1).long()
                w=(lut[packed]*(local*glob).repeat_interleave(16,dim=1)).half()
            tensors[k]=w
    save_file(tensors,str(dest)+'.tmp');Path(str(dest)+'.tmp').rename(dest)
    del tensors
d=json.loads((src/'dflash2/config.json').read_text());d.pop('quantization_config',None)
(draft/'config.json').write_text(json.dumps(d))
dest=draft/'df2-vocab-32k.u32'
if not dest.exists():dest.symlink_to(src/'dflash2'/dest.name)
