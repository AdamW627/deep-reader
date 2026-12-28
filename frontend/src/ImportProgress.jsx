import React from 'react';

const MB=1024*1024;
const size=n=>(n/MB).toFixed(n<10*MB?1:0)+' MB';
function label(p){
 if(p.stage==='connect')return p.via&&p.via!=='直连'?`正在经${p.via} 连接 ${p.host}…`:`正在连接 ${p.host}…`;
 if(p.stage==='reroute')return `正在换用${p.via}…`;
 if(p.stage==='retry')return '网站拦截了普通请求，正在模拟浏览器重试…';
 if(p.stage==='download')return '正在下载 PDF';
 if(p.stage==='process')return '正在解析 PDF（提取文字、段落和图表）…';
 if(p.stage==='open')return '正在打开论文…';
 return '正在准备导入…';
}

export default function ImportProgress({progress,children}){
 const {stage,received=0,total,note}=progress;
 const percent=stage==='download'&&total?Math.min(100,Math.round(received/total*100)):null;
 return <div className="link-progress" role="status">
  <div className="link-progress-label"><span>{label(progress)}</span>{children}</div>
  <div className={'progress-track'+(percent===null?' indeterminate':'')} role="progressbar" aria-label="导入进度" aria-valuemin={0} aria-valuemax={100} aria-valuenow={percent??undefined}><i style={percent===null?undefined:{width:percent+'%'}}/></div>
  {stage==='download'&&<small>{size(received)}{total?` / ${size(total)} · ${percent}%`:''}</small>}
  {note&&<small className="link-progress-note">{note}</small>}
 </div>;
}
