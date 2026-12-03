# Quadruped rigs (horse-type)

## Joint landmarks from an unrigged mesh
Place joint centers once and reuse them for every rig candidate so comparisons share the same skeleton error.

1. Ground the mesh (hooves at Z=0), facing -Y, then render orthographic side and front views with a known `ortho_scale` so pixels map to metres.
2. Find the distal joints from horizontal cross-sections per leg quadrant (slice every 3–4 cm, print depth/width): fetlock = bulge just above the hoof, cannon = narrowest band, carpus (fore) = bulge above the cannon, hock (hind) = where the posterior extent jumps (point of hock). Joint center = section centroid at that height.
3. Place the proximal joints from anatomy, inside the body: scapula top below the withers, point of shoulder ~8 cm behind the chest front, elbow at the top-rear of the forearm, hip joint ~one third from point of hip to point of buttock, stifle at the front of the thigh at about sheath height. Spine bones sit ~10–15 cm below the topline; the neck vertebrae run in the lower-middle of the neck.
4. Overlay the points on the ortho renders and look: every point must sit inside the silhouette and each limb chain must zig-zag the anatomical way (fore: elbow back, carpus over the cannon; hind: stifle forward, hock back).

Keep the landmarks in one JSON (one side; mirror X for the other) and generate every rig from it.

## Rigify horse metarig
- `from rigify.metarigs.Animals import horse; horse.create(meta)` in Edit Mode. Delete tail, mane, ear, jaw, eye and nose bones when the mesh has no such geometry or the test is locomotion only.
- Chains: `shoulder` (scapula) → `upper_arm` (shoulder→elbow) → `forearm` (→carpus) → `forefoot` (→fetlock) → `f_toe` (→coronet) → `f_hoof` (→toe); `pelvis` → `thigh` (hip→stifle) → `lower_leg` (→hock) → `hind_foot` (→fetlock) → `r_toe` → `r_hoof`.
- Generated controls: IK targets `forefoot_ik.L/R`, `hind_foot_ik.L/R`; IK/FK and stretch switches are custom props `IK_FK`, `IK_Stretch` on `upper_arm_parent.*` / `thigh_parent.*` (0 = IK). Body: `root`, `torso`, `hips`, `chest`, `neck`, `head`. Set `IK_Stretch = 0` for honest reach.

## Gait limits
- A standing bind pose usually has the legs close to full extension (shoulder/hip-to-fetlock distance within ~1 cm of the chain length). Horizontal hoof reach is then only `sqrt(L² − h²)`, which caps stance length and walk speed for any IK solver. Before choosing a speed, compute reach per leg and keep half the stance travel (`speed × duty × period / 2`) inside it, or the solver reports residuals / the feet skid.
- Real horses gain reach from scapula swing, fetlock drop and hoof breakover; adding those joints to an IK chain does not help if the bind legs are already straight.
- 4-beat walk: swing onsets LH 0, LF 0.25, RH 0.5, RF 0.75 of the cycle, duty ~0.6.

## Contact check
Measure planted-hoof speed on the evaluated mesh from the exported file (hoof vertex below ~1 cm for ≥4 consecutive frames), not only on IK targets or joints: a swing arc that reaches the ground before the end of its forward travel skids at touchdown while joint-level contact metrics still pass.
