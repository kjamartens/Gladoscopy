% DEMO_GLADOS  Drive a running Glados from MATLAB (start Glados with --api first).
%
%   addpath('<repo>/clients/matlab'); demo_glados
%
% Snaps an image, runs live mode for a few frames, runs a small MDA and waits
% for it, sends a signal, and shows an image in napari.

g = glados.Client.connect();
s = g.status();
fprintf('Connected to Glados (%s backend), live=%d, mda=%d\n', s.backend, s.live, s.mda);

% --- Snap ---
img = g.snap(20);
fprintf('Snapped %dx%d %s image, mean %.1f\n', size(img, 1), size(img, 2), class(img), mean(img(:)));

% --- Stage and exposure ---
[x, y] = g.getXY();
fprintf('XY at (%.2f, %.2f)\n', x, y);
g.moveXY(5, 5, true);
g.setExposure(15);

% --- Live: wait for frames ---
g.live(true);
[f, n] = g.latestFrame();
for k = 1:5
    [f, n] = g.latestFrame(n, 10);
end
fprintf('Live frame #%d, %dx%d\n', n, size(f, 1), size(f, 2));
g.live(false);

% --- Events in the background ---
g.on('mda', @(e) fprintf('  event: %s.%s\n', e.topic, e.type));

% --- A small MDA ---
seq = struct('time_plan', struct('interval', 0, 'loops', 3), ...
             'z_plan', struct('range', 2, 'step', 1), 'axis_order', 'tpcz');
g.runMda(seq);
ev = g.waitFor('mda.finished', 300);
fprintf('MDA finished: success=%d cancelled=%d\n', ev.data.success, ev.data.cancelled);
g.stopListening();

% --- Signal, and an image back into napari ---
g.signal('matlab_says', struct('hello', 'world', 'n', 42));
g.addLayer('from MATLAB', uint16(peaks(256) * 1000 + 5000));
L = g.layers();
if isstruct(L), L = num2cell(L); end
fprintf('Layers: %s\n', strjoin(cellfun(@(l) l.name, L, 'UniformOutput', false), ', '));
disp('Demo done.');
