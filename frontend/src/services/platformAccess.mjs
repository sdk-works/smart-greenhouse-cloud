export const PAGE_CAPABILITIES = {
  '/dashboard':'greenhouse.read', '/greenhouses':'greenhouse.read', '/field-monitor':'greenhouse.read',
  '/data':'greenhouse.read', '/landing':'greenhouse.read', '/devices':'devices.read',
  '/images':'images.read', '/deployments':'operations.read', '/inspection-batches':'operations.read',
  '/robot-control':'operations.control', '/users':'accounts.manage', '/settings':'system.manage',
  '/ai/chat':'ai.chat', '/ai/documents':'ai.knowledge', '/ai/images':'ai.images',
  '/ai/reviews':'ai.review', '/ai/team':'ai.team', '/ai/settings':'ai.models',
};
export function canOpen(principal,path) {
  const key=Object.keys(PAGE_CAPABILITIES).sort((a,b)=>b.length-a.length)
    .find(k=>path===k || path.startsWith(k+'/'));
  return Boolean(key && principal?.capabilities?.includes(PAGE_CAPABILITIES[key]));
}
export function firstAllowedPath(principal) {
  return Object.keys(PAGE_CAPABILITIES).find(path=>canOpen(principal,path)) || '/no-access';
}
