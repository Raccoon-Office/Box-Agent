import {RoundedBoxGeometry} from 'three/addons/geometries/RoundedBoxGeometry.js';

// Add scenery to ctx.scene or adjust the existing lights and ground here.
export async function decorate(ctx,{sun,rim,ground}) {}

// Called once per actor without a GLB. Return an unattached mesh or group.
export async function build({THREE:T,studio},spec) {
  if (spec.parts!==undefined) return; // Keep the geometry from the plan.
  const part=new T.Group();
  for (const side of [-1,1]) {
    const tile=new T.Mesh(new RoundedBoxGeometry(.34,.96,.56,5,.07),
      new T.MeshStandardMaterial({color:side>0?0xd45326:0xe9cc9c,roughness:.32,metalness:.36}));
    tile.position.x=side*.17;
    part.add(tile);
  }
  return part;
}
