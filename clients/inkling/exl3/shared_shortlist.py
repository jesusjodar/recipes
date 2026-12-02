"""Project only DFlash2's vocabulary rows using the verifier's original packed FP8 head."""
import numpy as np
import torch
import triton
import triton.language as tl

@triton.jit
def _shortlist(x,w,s,lut,vocab,y,M:tl.constexpr,N:tl.constexpr,K:tl.constexpr,BN:tl.constexpr):
    rows=tl.program_id(1)*16+tl.arange(0,16)
    cols=tl.program_id(0)*BN+tl.arange(0,BN)
    source=tl.load(vocab+cols,mask=cols<N,other=0).to(tl.int32)
    off=tl.arange(0,128)
    total=tl.full((16,BN),0,tl.float32)
    for b in range(K//128):
        k=b*128+off
        a=tl.load(x+rows[:,None]*K+k[None,:],mask=rows[:,None]<M,other=0)
        codes=tl.load(w+source[:,None]*K+k[None,:])
        values=tl.load(lut+codes.to(tl.int32)).to(tl.float32)
        scale=tl.load(s+(source//128)*(K//128)+b)
        total=tl.dot(a,tl.trans((values*scale[:,None]).to(tl.float16)),total)
    tl.store(y+rows[:,None]*N+cols[None,:],total,mask=(rows[:,None]<M)&(cols[None,:]<N))

def project(hidden,head,ids):
    a=hidden.reshape(-1,hidden.shape[-1]).half().contiguous()
    n=ids.numel()
    logits=torch.empty((a.shape[0],n),device=a.device,dtype=torch.float16)
    _shortlist[(triton.cdiv(n,64),triton.cdiv(a.shape[0],16))](a,head.packed,head.scale,head.lut,ids,logits,a.shape[0],n,a.shape[1],64)
    return logits.reshape(*hidden.shape[:-1],n)
