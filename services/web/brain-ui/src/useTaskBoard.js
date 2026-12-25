import { useEffect, useRef, useState } from 'react'
import { fetchBrain } from './auth'
import { isOpen, logRecord, mergeRecords } from './board'

export function useTaskBoard(onLogout, stream) {
  const [state,set]=useState({tasks:[],messages:[],loading:true,offset:0})
  const wake=useRef(null)
  useEffect(()=>{
    let timer, disposed=false, busy=false
    const abort=new AbortController()
    async function poll(){
      if(busy||disposed)return
      busy=true
      clearTimeout(timer)
      let delay=10000
      try{
        const data=await fetchBrain('/api/brain/board',{signal:abort.signal})
        if(disposed)return
        if(data.tasks.some(isOpen))delay=3500
        set({...data,offset:data.now-Date.now(),loading:false})
      }catch(error){
        if(disposed)return
        if(error.status===401)return onLogout()
        set(s=>({...s,error:error.message,loading:false}))
      }finally{
        busy=false
        if(!disposed)timer=setTimeout(poll,delay)
      }
    }
    wake.current=()=>{if(!busy){clearTimeout(timer); timer=setTimeout(poll,350)}}
    const show=()=>{if(!document.hidden)poll()}
    document.addEventListener('visibilitychange',show)
    poll()
    return ()=>{disposed=true;abort.abort();clearTimeout(timer);document.removeEventListener('visibilitychange',show)}
  },[onLogout])
  useEffect(()=>{wake.current?.()},[stream.beads,stream.wsStatus])
  return state
}

export function useBoardDetail(task, selected, paused, onLogout) {
  const [state,set]=useState({})
  const loadMore=useRef(null)
  const cache=useRef({})
  const id=selected||task.attempt_id||''
  const key=task.key+'@'+id+':'+(task.build_id||0)
  const live=!selected&&isOpen(task)
  useEffect(()=>{
    const controller=new AbortController()
    let timer,closed=false,busy=false
    const prior=cache.current.key===key?cache.current:null
    let records=prior?.records||[],before=prior?.before,skipped=prior?.skipped||false
    const poll=async(older=false)=>{
      if(busy||closed)return
      busy=true
      clearTimeout(timer)
      if(older)set(s=>({...s,loadingOlder:true}))
      try{
        const query=new URLSearchParams({attempt:id})
        if(older)query.set('before',String(before))
        const data=await fetchBrain('/api/brain/board/'+encodeURIComponent(task.key)+'?'+query,{signal:controller.signal})
        if(closed)return
        if(!id&&data.attempt)return
        const page=data.frames.map(frame=>logRecord(frame,task,data.attempt))
        // Reset on rotation or a gap larger than the page, leaving older history reachable.
        if(!older&&records.length&&page.length&&(page[0].cursor>records.at(-1).cursor || page.at(-1).cursor<records.at(-1).cursor)){
          records=[];before=undefined
        }
        if(older||before===undefined)before=data.before
        skipped=skipped||data.skipped
        records=mergeRecords(records,page)
        cache.current={...data,key,records,before,skipped}
        set(cache.current)
      }catch(error){
        if(closed)return
        if(error.status===401)return onLogout()
        set(s=>({...s,key,error:error.message,loadingOlder:false}))
      }finally{
        busy=false
        if(!closed&&live&&!paused)timer=setTimeout(poll,3000)
      }
    }
    loadMore.current=()=>poll(true)
    if(!prior)set({key,loading:true})
    if(!paused||!prior)poll()
    return ()=>{closed=true;controller.abort();clearTimeout(timer)}
  },[key,live,paused,onLogout])
  return {...(state.key===key?state:{loading:true}),loadEarlier:()=>loadMore.current?.()}
}
