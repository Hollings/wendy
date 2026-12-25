const paths={
 pulse:'M1 10h4l3-7 4 14 3-7h4',list:'M7 5h11M7 10h11M7 15h11M2 5h1M2 10h1M2 15h1',
 layers:'m10 2 8 4-8 4-8-4zM2 10l8 4 8-4M2 14l8 4 8-4',
 menu:'M2 5h16M2 10h16M2 15h16',play:'M6 3l10 7-10 7z',pause:'M7 4v12M13 4v12',
 search:'M14 8a6 6 0 1 0-12 0 6 6 0 1 0 12 0M12.5 12.5l5 5',
 all:'M3 3h5v5H3zM12 3h5v5h-5zM3 12h5v5H3zM12 12h5v5h-5z',
 check:'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M6 10l3 3 5-6',
 file:'M4 2h8l4 4v12H4zM12 2v5h4M7 10h6M7 13h5',
 folder:'M2 5h6l2 2h8v10H2z',chat:'M5 3h10a3 3 0 0 1 3 3v6a3 3 0 0 1-3 3H9l-5 3v-3a3 3 0 0 1-2-3V6a3 3 0 0 1 3-3z',
 send:'M2 9l16-7-6 16-3-7zM9 11l9-9',task:'M10 2l7 4v8l-7 4-7-4V6zM3 6l7 4 7-4M10 10v8',
 warn:'M10 2l9 16H1zM10 8v4M10 15h.01',cancel:'M5 5l10 10M5 15 15 5',right:'M7 4l6 6-6 6',back:'M13 4l-6 6 6 6',
 external:'M5 15 15 5M6 5h9v9',clock:'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M10 5v5l4 2',
 active:'M10 2a8 8 0 1 1-8 8M2 6l1-1M6 3l1-.5',moon:'M17 12A8 8 0 0 1 8 3a7.7 7.7 0 1 0 9 9z',
 term:'M2 3h16v14H2zM5 7l3 3-3 3M10 13h4',retry:'M3 9a7 7 0 1 1 1 5M3 4v5h5',
 branch:'M5 2v12M7 16a2 2 0 1 0-4 0 2 2 0 1 0 4 0M17 4a2 2 0 1 0-4 0 2 2 0 1 0 4 0M15 6c0 7-10 3-10 8',
 hash:'M8 3 6 17M14 3l-2 14M3 8h14M3 13h14',box:'M3 3h14v14H3zM6 10l3 3 5-6',
 fail:'M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M7 7l6 6M7 13l6-6'
}

export default function BoardIcon({name}) {
  return <svg viewBox="0 0 20 20" aria-hidden="true"><path d={paths[name] || paths.task} /></svg>
}
