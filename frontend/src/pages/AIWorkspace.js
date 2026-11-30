import React,{useEffect,useRef,useState} from 'react';
import {useParams,useNavigate} from 'react-router-dom';
import {Alert,Spin} from 'antd';

export default function AIWorkspace() {
  const {page='chat'}=useParams();
  const navigate=useNavigate();
  const navigateRef=useRef(navigate);navigateRef.current=navigate;
  const host=useRef(null), workspace=useRef(null);
  const [error,setError]=useState(''),[ready,setReady]=useState(false);
  const initialPage=useRef(page);
  useEffect(()=>{
    let active=true;
    const shadow=host.current.shadowRoot || host.current.attachShadow({mode:'open'});
    shadow.replaceChildren();
    const link=document.createElement('link');link.rel='stylesheet';link.href='/ai-assets/ai-workspace.css';
    const container=document.createElement('div');shadow.append(link,container);
    const bundle='/ai-assets/ai-workspace.js';
    import(/* webpackIgnore: true */ bundle).then(module=>{
      if(!active)return;
      workspace.current=module.mountWorkspace(container,{initialPage:initialPage.current,onNavigate:id=>{
        if(id==='users')navigateRef.current('/users');else navigateRef.current('/ai/'+id+window.location.search);
      }});
      setReady(true);
    }).catch(()=>{if(active)setError('AI 工作台加载失败，请刷新页面或联系管理员。');});
    return()=>{active=false;workspace.current?.unmount();workspace.current=null;};
  },[]);
  useEffect(()=>{if(ready)workspace.current?.navigate(page);},[page,ready]);
  return <section aria-label="AI 工作台" style={{minWidth:0}}>
    {error&&<Alert type="error" message={error}/>}
    {!ready&&!error&&<Spin tip="正在打开 AI 工作台"/>}
    <div ref={host}/>
  </section>;
}
