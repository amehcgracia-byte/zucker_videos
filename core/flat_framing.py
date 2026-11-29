"""One static crop on ordinary cameras, shared by review and final renders."""
import math

# A fixed-camera crop animates by 14% in Stage. Performer head safety and
# the final renderer must share this value so the first frame cannot clip a head.
FIXED_CROP_MOTION_ZOOM = 1.14

def validate(spec):
    if not isinstance(spec,dict):raise ValueError('Choose a camera framing')
    result={k:float(spec.get(k,default)) for k,default in [('zoom',1),('x',.5),('y',.5)]}
    if not all(math.isfinite(v) for v in result.values()) or not 1<=result['zoom']<=6 or not 0<=result['x']<=1 or not 0<=result['y']<=1:raise ValueError('Keep zoom between 1 and 6 and the focus inside the image')
    return result

def filtergraph(spec, aspect_ratio=None):
    v=validate(spec);z=v['zoom'];x=v['x'];y=v['y']
    if aspect_ratio is not None:
        aspect=float(aspect_ratio)
        if not math.isfinite(aspect) or not .1<=aspect<=10:
            raise ValueError('Choose a valid output aspect ratio')
        # Fit the destination rectangle BEFORE clamping its centre. A vertical
        # Push shot can pan across a landscape source even at zoom 1.
        return f"crop=w='max(2,floor(min(iw,ih*{aspect:.9f})/{z:.6f}/2)*2)':h='max(2,floor(min(ih,iw/{aspect:.9f})/{z:.6f}/2)*2)':x='max(0,min(iw-ow,iw*{x:.6f}-ow/2))':y='max(0,min(ih-oh,ih*{y:.6f}-oh/2))'"
    return f"crop=w='max(2,floor(iw/{z:.6f}/2)*2)':h='max(2,floor(ih/{z:.6f}/2)*2)':x='max(0,min(iw-ow,iw*{x:.6f}-ow/2))':y='max(0,min(ih-oh,ih*{y:.6f}-oh/2))'"
