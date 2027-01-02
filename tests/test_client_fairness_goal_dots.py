"""Fairness goal dots on first draw and resize, using synthetic people."""
import subprocess

from tests.test_client_toast_save import FAKE_DOM


def test_goal_dot_stacks_and_resize_work(client_modules):
    script = FAKE_DOM + r"""
import assert from 'node:assert/strict';
let resize, frame;
globalThis.ResizeObserver=class {constructor(cb){resize=cb;} observe(){} unobserve(){}};
globalThis.requestAnimationFrame=cb=>{frame=cb; return 1;};
const {goalDots}=await import(process.argv[1]+'/fairness.js');
const {legend}=await import(process.argv[1]+'/dom.js');
const person=(i,actual,expected=20)=>({
  name:'P'+i,actual,expected,low:expected-5,high:expected+5,
  status:actual<expected-5?'below':actual>expected+5?'above':'within'
});
function draw(rows){
  let opened;
  const key=legend();
  const box=goalDots(Object.freeze(rows.map(p=>Object.freeze(p))),'h',p=>opened=p,key);
  body.append(box,key.root);
  const dots=()=>box.querySelectorAll('circle');
  const refit=()=>{
    box.clientWidth=340;
    resize([{target:box,contentRect:{width:340,height:160}}]);
    frame();
  };
  return {key,box,dots,refit,clicked:dot=>{dot.click();return opened;}};
}
// The tallest stack just fits at 132 px (11 people at radius 5). Radius 3 is the floor.
for(const [n,radius] of [[7,8],[8,7],[9,6],[10,5],[11,5],[12,4],[13,4],[14,3]]){
  const chart=draw(Array.from({length:n},(_,i)=>person(i,20)));
  assert.equal(+chart.dots()[0].attrs.r,radius);
}
// Personal limits use distance from expected. Ties retain input order.
const own=draw([person(0,24,10),person(1,19),person(2,9,10),person(3,7)]);
assert.equal(own.box.querySelector('.fx-limit-word').textContent,'Their own share');
const position=d=>[+d.attrs.cx,+d.attrs.cy,+d.attrs.r];
assert.deepEqual(own.dots().map(d=>[own.clicked(d).name,...position(d)]),
  [['P3',36,68,8],['P1',252,68,8],['P2',252,50,8],['P0',522,68,8]]);

// Width, height, column count, first and last (x, y, radius) before and after resize.
const equalLoads=[[560,3888,1,[280,3859,3],[280,27,3]],
                  [340,3902,1,[168,3873,3],[168,41,3]]];
const mixedLoads=[[560,182,41,[14,152,4],[530,42,4]],
                  [340,254,40,[13,225,3],[320,137,3]]];
const work=[];
for(const [equal,layouts] of [[true,equalLoads],[false,mixedLoads]]){
  let reads=0;
  const rows=Array.from({length:480},(_,i)=>{
    const p=person(i,equal?20:i*17%41);
    return {...p,get actual(){reads++;return p.actual;}};
  });
  const ordered=rows.slice().sort((a,b)=>a.actual-b.actual);
  const chart=draw(rows);
  for(const [width,height,columns,first,last] of layouts){
    if(width===340){reads=0;chart.refit();work.push(reads);}
    await Promise.resolve(); // let the shared legend paint
    const dots=chart.dots();
    assert.equal(dots.length,rows.length);
    dots.forEach((d,i)=>{
      assert.equal(chart.clicked(d),ordered[i]);
      assert.equal(d.attrs['data-lg'],chart.key.root.attrs['data-lg-key']+':is:'+ordered[i].status);
    });
    assert.equal(dots[0].attrs['data-tip'],equal?'P0: 20 h':'P0: 0 h, 15 h under');
    assert.deepEqual(chart.box.querySelectorAll('.fx-limit-word').map(n=>n.textContent),
      ['Minimum 15 h','Limit 25 h','Equal share 20 h']);
    assert.deepEqual(chart.key.root.children.map(n=>n.textContent),equal
      ? ['Within the goal','Allowed']
      : ['Over the limit','Within the goal','Under the minimum','Allowed']);
    assert.equal(chart.box.firstChild.attrs.viewBox,`0 0 ${width} ${height}`);
    assert.equal(new Set(dots.map(d=>d.attrs.cx)).size,columns);
    assert.deepEqual(position(dots[0]),first);
    assert.deepEqual(position(dots.at(-1)),last);
  }
}
// Resize needs at most six placement passes and two label reads per person.
// Equal loads overflow early, leaving one full pass and one read per label.
assert.ok(work[0]<=3*480 && work[1]<=8*480, 'Resize reads (equal, mixed): '+work);
"""
    result = subprocess.run(
        ['node', '--input-type=module', '-e', script, client_modules.as_uri()],
        capture_output=True, text=True, timeout=15,
    )
    assert result.returncode == 0, result.stderr
