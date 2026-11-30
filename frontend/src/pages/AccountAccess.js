import React,{useEffect,useState} from 'react';
import {Alert,Button,Card,Checkbox,Drawer,Form,Select,Space,Switch,Table,Tag,message} from 'antd';
import api from '../services/api';

export default function AccountAccess() {
  const [users,setUsers]=useState([]),[catalog,setCatalog]=useState([]),[greenhouses,setGreenhouses]=useState([]);
  const [editing,setEditing]=useState(null),[loading,setLoading]=useState(false),[saving,setSaving]=useState(false);
  const [companyWide,setCompanyWide]=useState(true),[error,setError]=useState('');
  const [form]=Form.useForm();
  const load=async()=>{
    setLoading(true);setError('');
    try {
      const [u,c,g]=await Promise.all([api.get('/platform/users'),api.get('/platform/capabilities'),api.get('/greenhouses/')]);
      setUsers(u.data.items);setCatalog(c.data.items);setGreenhouses(g.data);
    }catch(e){setError(e.response?.data?.detail||'账号权限加载失败');}finally{setLoading(false);}
  };
  useEffect(()=>{load();},[]);
  const edit=user=>{setEditing(user);setCompanyWide(user.greenhouse_ids===null);
    form.setFieldsValue({capabilities:user.capabilities,greenhouse_ids:user.greenhouse_ids||[],ai_role:user.ai_role,ai_domains:user.ai_domains});};
  const save=async values=>{
    setSaving(true);
    try{await api.put('/platform/users/'+editing.id+'/access',{...values,greenhouse_ids:companyWide?null:values.greenhouse_ids||[]});
      message.success('权限已保存，后续访问立即按新权限校验');setEditing(null);load();
    }catch(e){message.error(e.response?.data?.detail||'保存失败');}finally{setSaving(false);}
  };
  return <Card title="统一账号与权限" extra={<Button onClick={load}>刷新</Button>}>
    <p style={{color:'#687f75'}}>一个账号同时用于温室管理与 AI。功能权限决定能做什么，棚区范围决定能看哪些现场数据，AI 领域决定能使用哪些知识。</p>
    {error&&<Alert type="error" message={error}/>}
    <Table rowKey="id" loading={loading} dataSource={users} pagination={{pageSize:12}} scroll={{x:720}} columns={[
      {title:'账号',dataIndex:'username'},
      {title:'平台角色',dataIndex:'role'},
      {title:'状态',dataIndex:'active',render:v=><Tag color={v?'green':'default'}>{v?'启用':'停用'}</Tag>},
      {title:'可用功能',dataIndex:'capabilities',render:values=><Space wrap>{values.map(k=><Tag key={k}>{catalog.find(c=>c.key===k)?.label||k}</Tag>)}</Space>},
      {title:'棚区范围',dataIndex:'greenhouse_ids',render:ids=>ids===null?'公司范围内全部棚区':ids.length+' 个指定棚区'},
      {title:'操作',render:(_,u)=><Button onClick={()=>edit(u)}>配置权限</Button>},
    ]}/>
    <Drawer title={editing?'配置 '+editing.username+' 的权限':''} width={Math.min(620,window.innerWidth)} open={!!editing} onClose={()=>setEditing(null)}>
      <Form form={form} layout="vertical" onFinish={save}>
        <Form.Item name="capabilities" label="允许使用的功能（可全部取消）">
          <Checkbox.Group options={catalog.map(c=>({label:c.label,value:c.key,disabled:!c.grantable}))}/>
        </Form.Item>
        <Form.Item label="查看公司范围内全部棚区"><Switch checked={companyWide} onChange={setCompanyWide}/></Form.Item>
        {!companyWide&&<Form.Item name="greenhouse_ids" label="指定棚区（留空表示无现场数据权限）">
          <Select mode="multiple" options={greenhouses.map(g=>({value:g.id,label:g.name}))}/>
        </Form.Item>}
        <Form.Item name="ai_role" label="AI 协作角色"><Select options={[
          {value:'employee',label:'使用者'},{value:'expert',label:'专家审核'},{value:'manager',label:'部门协作管理'},
          ...(catalog.find(c=>c.key==='ai.models')?.grantable?[{value:'admin',label:'AI 平台管理'}]:[]),
        ]}/></Form.Item>
        <Form.Item name="ai_domains" label="可用知识领域"><Checkbox.Group options={['种植管理','农业物联网','农业销售','设计']}/></Form.Item>
        <Alert type="info" message="平台角色仍限制设备控制与账号管理；不能通过勾选功能越过角色边界。"/>
        <Button style={{marginTop:20}} type="primary" htmlType="submit" loading={saving}>保存权限</Button>
      </Form>
    </Drawer>
  </Card>;
}
