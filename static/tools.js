import {flag, number, plain, select} from './ui.js';

export const groups = {
  'Measure': ['ruler', 'trace', 'density', 'width', 'profile', 'bow', 'skew'],
  'Inspect': ['anomaly', 'splice', 'surface', 'lighting', 'shade', 'shade-groups', 'loupe', 'defect'],
  'Compare': ['pattern', 'motif-match', 'registration', 'abrasion', 'shrink', 'rectify'],
};

const direction = (name, value) => select('axis', name, value, ['along','across']);
const signal = select('signal', 'Colour signal', 'luma', ['luma','red-green','blue-gold','chroma']);
const polarity = (value, extra = []) => select('polarity', 'Feature contrast', value, ['dark','light', ...extra]);
export const tools = {
  ruler: {name:'Photo ruler', draw:'points', hint:'Click the two ends of a known length. Add another segment if you have a second ruler.',
    fields:[number('length_mm','Known length (mm)',100,{min:.02}), plain('label','Ruler name','Photo ruler')]},
  trace: {name:'Point trace', draw:'points', hint:'Click consecutive points along the route to measure.'},
  density: {name:'Weave density', draw:'region', hint:'Drag a box over evenly lit yarn. The warp and weft traces use the original pixels.',
    fields:[select('axis','Weave direction','both',['both','warp','weft']), number('min_period_px','Min. spacing (px)',3,{min:2}), number('max_period_px','Max. spacing (px)',26,{min:3}), flag('straighten','Search for skew',true)]},
  width: {name:'Usable width', draw:'region', hint:'Include both cloth edges and visible background within the box.',
    fields:[number('bands','Sample bands',24,{min:4}), number('margin_px','Trim each edge (px)',6,{min:0}), number('minimum_mm','Required width (mm)',0,{min:0}), flag('trim_lint','Exclude lint fringe')]},
  profile: {name:'Image profile', draw:'points', hint:'Click points across the feature. Side samples follow the local perpendicular.',
    fields:[select('channel','Signal','luma',['luma','red','green','blue','red-green','blue-gold']), number('half_width_px','Side samples (px)',3,{min:0}), select('statistic','Across-line reading','median',['median','mean','darkest','lightest']), number('prominence','Peak prominence',.05,{min:.002})]},
  bow: {name:'Weft bow', draw:'bow', hint:'Drag a box around one thread. Optionally mark its left and right ends.',
    fields:[number('bands','Cross-roll bands',32,{min:6}), number('tolerance_pct','Bow limit (%)',2,{min:.05}), number('search_px','Search radius (px)','',{min:2}), polarity('dark')]},
  skew: {name:'Cross-roll skew', draw:'region', hint:'Draw a cloth area to compare yarn direction in bands.',
    fields:[number('bands','Number of bands',8,{min:3}), number('confidence_pct','Confidence (%)',22,{min:1})]},
  anomaly: {name:'Contrast defects', draw:'region', hint:'Drag around the suspected mark and nearby cloth. Review each candidate before confirming.',
    fields:[polarity('dark',['both']), number('area_px','Min. mark area (px²)',18,{min:1}), number('contrast','Min. contrast',.07,{min:.005,max:.7}), number('background_px','Background radius (px)',7,{min:1.5}), flag('include_fringe','Include cut-off marks',true)]},
  splice: {name:'Splice gap', draw:'region', hint:'Place the expected gap close to the middle of the box or enter its source Y.',
    fields:[number('target_px','Expected gap Y (px)',''), number('bands','Cross-roll columns',24,{min:4}), number('limit_mm','Max. gap (mm)',0,{min:0}), number('contrast','Gap contrast',.095,{min:.025})]},
  surface: {name:'Surface fibres', draw:'region', hint:'Sample a raking-light photograph of the fabric face.',
    fields:[polarity('light'),number('min_radius','Min. radius (px)',1.4,{min:.8}),number('max_radius','Max. radius (px)',5,{min:.8}),number('tiles','Grid per side',6,{min:2})]},
  lighting: {name:'Reference-card lighting', draw:'region', hint:'Select a matte neutral card under the same illumination.',
    fields:[number('divisions','Tiles per side',6,{min:3}),number('tolerance_pct','Allowed light variation (%)',12,{min:.2})]},
  shade: {name:'Shade comparison', draw:'patches', pair:'optional', hint:'Drag two or more swatches. Use the same lighting for paired photos.',
    fields:[number('reference_sample','Reference swatch',1,{min:1}), number('tolerance','ΔE00 limit',2,{min:.05}),number('clip_pct','Outlier clip (%)',5,{min:0,max:30})]},
  'shade-groups': {name:'Shade groups', draw:'patches', pair:'optional', hint:'Drag one box per fabric swatch (any photo). Add reference-card numbers, box each same-number card in that swatch’s photo and tick the clear ones. Plans require one shared card number and every corrected pairwise ΔE00 inside the limit.',
    fields:[number('tolerance','ΔE00 limit',2,{min:.05}),number('clip_pct','Outlier clip (%)',5,{min:0,max:30})]},
  loupe: {name:'Original pixel loupe', draw:'single', hint:'Click a pixel to show its exact RGB and nearby cloth at native resolution.',
    fields:[number('radius_px','Neighborhood radius (px)',10,{min:1,max:70}),select('view','Display','original',['original','luma','contrast'])]},
  defect: {name:'Mark a defect', draw:'region', hint:'Draw the defect on a calibrated photo. Confirm it from the Defects register.',
    fields:[plain('label','Defect label','',{required:true,full:true}), select('severity','Severity','major',['minor','major','critical']), select('category','Defect type','mark',['mark','missing-thread','foreign-fibre','stain','tear','hole','other'])]},
  pattern: {name:'Print repeat', draw:'region', hint:'Include multiple complete motifs along the chosen roll direction. Save a calibrated along-roll repeat to use in the Cut room.',
    fields:[direction('Direction','along'),signal,number('min_period_px','Minimum repeat (px)',12,{min:4}),number('max_period_px','Maximum repeat (px)','',{min:5}), select('motif','Motif contrast','dark',['dark','light']),number('bands','Sample bands',5,{min:1})]},
  'motif-match': {name:'Find print motif', draw:'region', pair:true, hint:'Draw the first motif box and a longer search region in the second photo.',
    fields:[direction('Direction','along'),signal,number('stride','Search stride (px)',1,{min:1})]},
  registration: {name:'Align photos', draw:'pairs', pair:true, hint:'Mark a point on the first photo, then click the matching point on the second. Repeat where the cloth overlaps.',
    fields:[number('tolerance','Point tolerance (px)',5,{min:.5}),number('refine_px','Image refinement radius',0,{min:0,max:45})]},
  abrasion: {name:'Wear comparison', draw:'region', pair:true, hint:'Draw matching sample corners on both photos. Add optional untreated reference boxes.',
    fields:[number('minimum_change','Minimum brightness change',.068,{min:.01}),number('window_px','Texture window (px)',9,{min:3})]},
  shrink: {name:'Swatch shrinkage', draw:'points', pair:true, hint:'Click four corners in order, starting at the same corner on each calibrated photo.'},
  rectify: {name:'Rectify swatch', draw:'points', hint:'Click the four corners clockwise, starting from the upper left.',
    fields:[number('width_px','Output width (px)',500,{min:80,max:1600}), number('width_mm','Swatch width (mm)','',{min:.1}),number('height_mm','Swatch height (mm)','',{min:.1})]},
};
