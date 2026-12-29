/** Dependency-free loader used by the isolated boot shell. */
export function lazy<M extends object>(ask:()=>Promise<M>){
  let coming:Promise<M>|null=null;
  const load=()=>coming??=ask().catch(error=>{coming=null;throw error;});
  return {load};
}
