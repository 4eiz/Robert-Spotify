import {notFound} from 'next/navigation';
import {resolveRoute} from '../../routes';

export default async function FamilyPage({params}: {params: Promise<{id:string}>}) {
  const {id}=await params;
  if(!resolveRoute('/family/'+id))notFound();
  return null;
}
