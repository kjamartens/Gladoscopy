classdef Client < handle
    %GLADOS.CLIENT  MATLAB client for the Glados external API.
    %
    %   g = glados.Client.connect();          % finds the running Glados
    %   s = g.status();
    %   img = g.snap(50);                      % uint16 image, MATLAB (row, col) order
    %   g.live(true);
    %   [img, n] = g.latestFrame();            % newest frame and its counter
    %   [img, n] = g.latestFrame(n);           % block for the next one
    %   g.live(false);
    %
    %   seq = struct('time_plan', struct('interval', 0, 'loops', 5), ...
    %                'z_plan', struct('range', 4, 'step', 1), 'axis_order', 'tpcz');
    %   g.runMda(seq, 'C:/data', 'matlab_test');
    %   ev = g.waitFor('mda.finished', 300);
    %
    %   % Hardware-triggered MDA: send no trigger before the camera is armed.
    %   g.runMda(seq, 'C:/data', 'triggered');
    %   armed = g.waitFor('mda.armed', 60);    % armed.data.n_images_expected pulses to send
    %
    %   g.on('recipe.node', @(e) disp(e.data));   % callbacks from a timer
    %   g.stopListening();
    %
    % Events are long-polled (MATLAB has no built-in WebSocket client). Images
    % are fetched as raw bytes and converted from numpy's row-major order.
    % Requires R2016b+ (matlab.net.http). Errors raise 'glados:http'.

    properties
        Url char = 'http://127.0.0.1:8765'
        Token char = ''
        Timeout double = 120
        % Event seq at the start of the last command (POST/PUT/DELETE); where
        % waitFor resumes by default, so it cannot miss what that command caused.
        LastCommandSeq double = []
    end

    properties (Access = private)
        PollTimer = []
        Listeners = struct('topic', {}, 'callback', {})
        Since double = []
    end

    methods (Static)
        function obj = connect(url, token)
            %CONNECT  Connect via the discovery file Glados writes, or a URL.
            if nargin < 1, url = ''; end
            if nargin < 2, token = ''; end
            info = glados.Client.readRuntimeFile();
            if isempty(url)
                if isfield(info, 'url'), url = info.url; else, url = 'http://127.0.0.1:8765'; end
            end
            if isempty(token) && isfield(info, 'token') && ~isempty(info.token)
                token = info.token;
            end
            obj = glados.Client(url, token);
            obj.request('GET', '/ping');
        end

        function info = readRuntimeFile()
            info = struct();
            if ispc
                base = getenv('LOCALAPPDATA');
            elseif ismac
                base = fullfile(getenv('HOME'), 'Library', 'Application Support');
            else
                base = fullfile(getenv('HOME'), '.local', 'share');
            end
            f = fullfile(base, 'Glados-PycroManager', 'api_runtime.json');
            if isfile(f)
                info = jsondecode(fileread(f));
            end
        end

        function img = bytesToImage(bytes, shapeStr, dtype)
            %BYTESTOIMAGE  Raw numpy bytes (C order) -> MATLAB array of the same shape.
            shape = str2double(strsplit(shapeStr, ','));
            cls = glados.Client.matlabClass(dtype);
            data = typecast(uint8(bytes(:)), cls);
            if numel(shape) == 1
                img = data(:);
                return
            end
            img = reshape(data, fliplr(shape));
            img = permute(img, numel(shape):-1:1);
        end

        function [bytes, shapeStr, dtype] = imageToBytes(img)
            %IMAGETOBYTES  MATLAB array -> numpy C-order bytes, shape and dtype.
            nd = ndims(img);
            data = permute(img, nd:-1:1);
            bytes = typecast(data(:), 'uint8');
            shapeStr = strjoin(arrayfun(@num2str, size(img), 'UniformOutput', false), ',');
            dtype = glados.Client.numpyType(class(img));
        end

        function s = enc(s)
            %ENC  One URL path segment. matlab.net.URI percent-encodes the path
            %   itself (pre-encoding gave 'from%2520MATLAB'); only '/' is escaped here.
            s = strrep(char(s), '/', '%2F');
        end

        function cls = matlabClass(dtype)
            switch dtype
                case {'float32'}, cls = 'single';
                case {'float64'}, cls = 'double';
                case {'bool'}, cls = 'uint8';
                otherwise, cls = dtype;   % uint8/uint16/int16/uint32/int32/int64/uint64
            end
        end

        function dtype = numpyType(cls)
            switch cls
                case 'single', dtype = 'float32';
                case 'double', dtype = 'float64';
                case 'logical', dtype = 'bool';
                otherwise, dtype = cls;
            end
        end
    end

    methods
        function obj = Client(url, token)
            if nargin >= 1 && ~isempty(url), obj.Url = strip(url, 'right', '/'); end
            if nargin >= 2 && ~isempty(token), obj.Token = token; end
        end

        function delete(obj)
            obj.stopListening();
        end

        %% ---------------------------------------------------------- HTTP
        function [data, headers] = request(obj, method, path, body, params, rawBody, timeout)
            %REQUEST  One API call. body: struct/cell (JSON); rawBody: {bytes, shape, dtype}.
            import matlab.net.http.*
            if nargin < 4, body = []; end
            if nargin < 5, params = struct(); end
            if nargin < 6, rawBody = {}; end
            if nargin < 7 || isempty(timeout), timeout = obj.Timeout; end
            uri = matlab.net.URI([obj.Url '/api/v1' path]);
            names = fieldnames(params);
            q = matlab.net.QueryParameter.empty;
            for k = 1:numel(names)
                v = params.(names{k});
                if isempty(v), continue; end
                if islogical(v), v = lower(mat2str(v)); end
                if isnumeric(v), v = num2str(v, 17); end
                q(end+1) = matlab.net.QueryParameter(names{k}, v); %#ok<AGROW>
            end
            if ~isempty(q), uri.Query = q; end
            fields = HeaderField.empty;
            if ~isempty(obj.Token)
                fields(end+1) = HeaderField('Authorization', ['Bearer ' obj.Token]);
            end
            req = RequestMessage(method);
            if ~isempty(rawBody)
                fields(end+1) = HeaderField('Content-Type', 'application/octet-stream');
                fields(end+1) = HeaderField('X-Glados-Shape', rawBody{2});
                fields(end+1) = HeaderField('X-Glados-Dtype', rawBody{3});
                req.Body = MessageBody(rawBody{1});
            elseif ~isempty(body) || isstruct(body)
                fields(end+1) = HeaderField('Content-Type', 'application/json');
                % Raw Payload: Data with a JSON content type is JSON-encoded again
                % (a char becomes a JSON string, uint8 a JSON array).
                b = MessageBody();
                b.Payload = unicode2native(jsonencode(body), 'UTF-8');
                req.Body = b;
            end
            req.Header = fields;
            opts = HTTPOptions('ConnectTimeout', 20, 'ResponseTimeout', timeout, ...
                               'ConvertResponse', false);
            resp = req.send(uri, opts);
            status = double(resp.StatusCode);
            headers = resp.Header;
            raw = resp.Body.Data;
            ctype = '';
            f = resp.getFields('Content-Type');
            if ~isempty(f), ctype = char(f(1).Value); end
            if ~strcmpi(method, 'GET')
                s = resp.getFields('X-Glados-Seq');
                if ~isempty(s), obj.LastCommandSeq = str2double(s(1).Value); end
            end
            if startsWith(ctype, 'application/json')
                if ischar(raw) || isstring(raw)
                    text = char(raw);   % ConvertResponse=false still decodes text types
                else
                    text = native2unicode(uint8(raw(:))', 'UTF-8');
                end
                if isempty(text), data = []; else, data = jsondecode(text); end
            else
                data = uint8(raw(:));
            end
            if status >= 400
                detail = '';
                if isstruct(data) && isfield(data, 'detail'), detail = data.detail; end
                if ~ischar(detail) && ~isstring(detail), detail = jsonencode(detail); end
                if ~ischar(data) && ~isstruct(data) && ~isempty(data), detail = char(data(:)'); end
                err = '';
                if isstruct(data) && isfield(data, 'error'), err = data.error; end
                error('glados:http', 'HTTP %d %s: %s', status, err, detail);
            end
        end

        function [img, frame, meta] = getImage(obj, path, params)
            if nargin < 3, params = struct(); end
            params.format = 'raw';
            [bytes, headers] = obj.request('GET', path, [], params);
            shape = char(headers(strcmpi([headers.Name], 'X-Glados-Shape')).Value);
            dtype = char(headers(strcmpi([headers.Name], 'X-Glados-Dtype')).Value);
            img = glados.Client.bytesToImage(bytes, shape, dtype);
            frame = [];
            fr = headers(strcmpi([headers.Name], 'X-Glados-Frame'));
            if ~isempty(fr), frame = str2double(fr(1).Value); end
            meta = struct('shape', shape, 'dtype', dtype);
        end

        %% -------------------------------------------------------- system
        function s = status(obj),        s = obj.request('GET', '/status'); end
        function c = capabilities(obj),  c = obj.request('GET', '/capabilities'); end

        %% ------------------------------------------------------ hardware
        function img = snap(obj, exposureMs, showInNapari)
            if nargin < 2, exposureMs = []; end
            if nargin < 3, showInNapari = true; end
            body = struct('show_in_napari', showInNapari);
            if ~isempty(exposureMs), body.exposure_ms = exposureMs; end
            obj.request('POST', '/snap', body);
            img = obj.getImage('/images/snap');
        end
        function e = getExposure(obj), r = obj.request('GET', '/exposure'); e = r.exposure_ms; end
        function e = setExposure(obj, ms)
            r = obj.request('PUT', '/exposure', struct('exposure_ms', ms)); e = r.exposure_ms;
        end
        function [x, y] = getXY(obj), r = obj.request('GET', '/stage/xy'); x = r.x; y = r.y; end
        function [x, y] = moveXY(obj, x, y, relative)
            if nargin < 4, relative = false; end
            r = obj.request('PUT', '/stage/xy', struct('x', x, 'y', y, 'relative', relative));
            x = r.x; y = r.y;
        end
        function z = getZ(obj), r = obj.request('GET', '/stage/z'); z = r.z; end
        function z = moveZ(obj, z, relative)
            if nargin < 3, relative = false; end
            r = obj.request('PUT', '/stage/z', struct('z', z, 'relative', relative)); z = r.z;
        end
        function g = configGroups(obj), g = obj.request('GET', '/config-groups'); end
        function r = setConfig(obj, group, preset)
            r = obj.request('PUT', ['/config-groups/' glados.Client.enc(group)], struct('preset', preset));
        end
        function v = getProperty(obj, device, prop)
            r = obj.request('GET', ['/devices/' glados.Client.enc(device) '/properties/' glados.Client.enc(prop)]);
            v = r.value;
        end
        function v = setProperty(obj, device, prop, value)
            r = obj.request('PUT', ['/devices/' glados.Client.enc(device) '/properties/' glados.Client.enc(prop)], ...
                            struct('value', value));
            v = r.value;
        end
        function r = setRoi(obj, x, y, w, h)
            r = obj.request('PUT', '/roi', struct('x', x, 'y', y, 'width', w, 'height', h));
        end
        function r = clearRoi(obj), r = obj.request('DELETE', '/roi'); end

        %% --------------------------------------------------- acquisition
        function r = live(obj, on)
            r = obj.request('PUT', '/live', struct('on', logical(on), 'wait', true));
        end
        function [img, frame] = latestFrame(obj, after, timeout)
            %LATESTFRAME  Newest frame; with AFTER, block until a newer one arrives.
            params = struct();
            if nargin >= 2 && ~isempty(after), params.after = after; end
            if nargin >= 3, params.timeout = timeout; end
            [img, frame] = obj.getImage('/images/latest', params);
        end
        function r = runMda(obj, sequence, saveFolder, saveName, layerName, varargin)
            %RUNMDA  Start an MDA from a useq-schema struct. Wait with waitFor('mda.finished').
            %   Name-value options after layerName:
            %     'repeats'        struct of repeat loops, e.g. struct('r1', 10) or
            %                      struct('r1', struct('count', 10, 'interval_s', 5))
            %     'loop_order'     cell array, outermost loop first: {'r2','p','r1','z','t'}
            %     'alternate'      loops that snake: char, string or cellstr, e.g. 'z' or
            %                      {'z'}. On every other pass of the loops around it the
            %                      loop runs in reverse (z: bottom-top, top-bottom, ...),
            %                      with no move at a turnaround. Indices still name the
            %                      position, so the data's z axis is the physical plane.
            %                      Needs capability 'mda.alternate' (capabilities()).
            %     'store_metadata' logical (default true): write <name>_metadata.json and
            %                      <name>_frames.csv next to a saved acquisition
            %     'arm_once'       logical (default false): externally triggered camera.
            %                      Arms the camera ONCE for the whole plan and moves Z/XY/
            %                      channel between trigger blocks while it stays armed, so
            %                      no trigger is lost to a re-arm. All intervals must be 0
            %                      (the trigger sets the timing); one exposure for all frames.
            %     'trigger_timeout_s'  seconds without a frame before the run ends with
            %                      what it has (default 60)
            %   Example: g.runMda(seq, 'C:\data', 'run', 'MDA', 'repeats', struct('r1', 3), ...
            %                     'loop_order', {'r1','z','t'}, 'alternate', 'z');
            %   For hardware triggers, first wait for waitFor('mda.armed'): the event's data
            %   holds id, layer_name, save_path_expected and n_images_expected, and is
            %   published once the camera is ready for triggers (earlier ones are lost).
            body = struct('sequence', sequence);
            if nargin >= 3 && ~isempty(saveFolder)
                if nargin < 4, saveName = 'matlab'; end
                body.save = struct('folder', saveFolder, 'name', saveName);
            end
            if nargin >= 5 && ~isempty(layerName), body.layer_name = layerName; end
            for k = 1:2:numel(varargin)
                value = varargin{k + 1};
                switch lower(varargin{k})
                    case 'repeats'
                        keys = fieldnames(value);
                        for i = 1:numel(keys)
                            if ~isstruct(value.(keys{i}))
                                value.(keys{i}) = struct('count', value.(keys{i}));
                            end
                        end
                        body.repeats = value;
                    case 'loop_order'
                        body.loop_order = glados.Client.toNameList(value);
                    case 'alternate'
                        body.alternate = glados.Client.toNameList(value);
                    case 'store_metadata'
                        body.store_metadata = logical(value);
                    case 'arm_once'
                        body.arm_once = logical(value);
                    case 'trigger_timeout_s'
                        body.trigger_timeout_s = double(value);
                    otherwise
                        error('glados:runMda', 'Unknown option "%s".', varargin{k});
                end
            end
            r = obj.request('POST', '/mda', body);
        end
        function r = mdaState(obj), r = obj.request('GET', '/mda'); end
        function r = cancelMda(obj), r = obj.request('DELETE', '/mda'); end
        function r = lastAcquisition(obj), r = obj.request('GET', '/mda/last'); end
        function r = lastAcquisitionMetadata(obj, frames)
            %LASTACQUISITIONMETADATA  Metadata stored with the last saved MDA.
            %   r.summary holds the plan and every device property; with FRAMES true,
            %   r.columns and r.rows hold one row per frame (axes, ns timestamps).
            %   The same table is the <name>_frames.csv file: readtable(r.frames_path).
            if nargin < 2, frames = false; end
            if frames, path = '/mda/last/metadata?frames=true'; else, path = '/mda/last/metadata'; end
            r = obj.request('GET', path);
        end
        function img = lastAcquisitionFrame(obj, varargin)
            %LASTACQUISITIONFRAME  e.g. lastAcquisitionFrame('time', 2, 'z', 1)
            params = struct(varargin{:});
            img = obj.getImage('/mda/last/frame', params);
        end

        %% ------------------------------------------------------- recipes
        function e = recipeExamples(obj), e = obj.request('GET', '/recipes/examples'); end
        function r = loadRecipe(obj, path), r = obj.request('POST', '/recipes/load', struct('path', path)); end
        function r = runRecipe(obj, mode)
            if nargin < 2, mode = 'full'; end
            r = obj.request('POST', '/recipes/run', struct('mode', mode));
        end
        function r = stopRecipe(obj), r = obj.request('POST', '/recipes/stop'); end
        function r = recipeState(obj), r = obj.request('GET', '/recipes/state'); end
        function v = getVariable(obj, name)
            r = obj.request('GET', ['/recipes/variables/' glados.Client.enc(name)]); v = r.value;
        end
        function r = setVariable(obj, name, value)
            r = obj.request('PUT', ['/recipes/variables/' glados.Client.enc(name)], struct('value', value));
        end

        %% --------------------------------------------------- RT analysis
        function m = rtMethods(obj), m = obj.request('GET', '/rt/methods'); end
        function r = rtActivate(obj, fn, params)
            if nargin < 3, params = struct(); end
            r = obj.request('POST', ['/rt/' glados.Client.enc(fn) '/activate'], struct('params', params));
        end
        function r = rtDeactivate(obj, fn), r = obj.request('POST', ['/rt/' glados.Client.enc(fn) '/deactivate']); end
        function r = rtResult(obj, fn), r = obj.request('GET', ['/rt/' glados.Client.enc(fn) '/result']); end

        %% -------------------------------------------------------- napari
        function l = layers(obj), l = obj.request('GET', '/napari/layers'); end
        function r = addLayer(obj, name, img, colormap)
            %ADDLAYER  Show a MATLAB array in napari (replaces a layer of that name).
            [bytes, shape, dtype] = glados.Client.imageToBytes(img);
            params = struct('shape', shape, 'dtype', dtype);
            if nargin >= 4, params.colormap = colormap; end
            r = obj.request('PUT', ['/napari/layers/' glados.Client.enc(name)], [], params, ...
                            {bytes, shape, dtype});
        end
        function img = layerData(obj, name), img = obj.getImage(['/napari/layers/' glados.Client.enc(name) '/data']); end
        function r = removeLayer(obj, name), r = obj.request('DELETE', ['/napari/layers/' glados.Client.enc(name)]); end

        %% ------------------------------------------------------- signals
        function r = signal(obj, name, value, asVariable)
            if nargin < 3, value = []; end
            if nargin < 4, asVariable = false; end
            r = obj.request('POST', ['/signals/' glados.Client.enc(name)], ...
                            struct('value', value, 'as_variable', asVariable));
        end

        %% -------------------------------------------------------- events
        function [events, lastSeq] = events(obj, since, timeout, topics)
            %EVENTS  One long-poll: events after SINCE (cell array of structs).
            if nargin < 3, timeout = 25; end
            if nargin < 4, topics = ''; end
            params = struct('since', since, 'timeout', timeout, 'topics', topics);
            r = obj.request('GET', '/events', [], params, {}, timeout + 15);
            lastSeq = r.last_seq;
            events = r.events;
            if isstruct(events), events = num2cell(events); end
        end

        function ev = waitFor(obj, name, timeout, since)
            %WAITFOR  Block until an event NAME (e.g. 'mda.finished') arrives.
            if nargin < 3, timeout = 60; end
            if nargin < 4 || isempty(since), since = obj.LastCommandSeq; end
            if isempty(since)
                r = obj.request('GET', '/events'); since = r.last_seq;
            end
            t0 = tic;
            while true
                remaining = timeout - toc(t0);
                if remaining <= 0
                    error('glados:timeout', 'no %s event within %g s', name, timeout);
                end
                [evs, since] = obj.events(since, min(remaining, 25), name);
                for k = 1:numel(evs)
                    e = evs{k};
                    if strcmp([e.topic '.' e.type], name) || strcmp(e.topic, name)
                        ev = e;
                        return
                    end
                end
            end
        end

        function on(obj, topic, callback)
            %ON  Call CALLBACK(event) for events matching TOPIC, from a polling timer.
            obj.Listeners(end+1) = struct('topic', topic, 'callback', callback);
            if isempty(obj.PollTimer) || ~isvalid(obj.PollTimer)
                r = obj.request('GET', '/events');
                obj.Since = r.last_seq;
                obj.PollTimer = timer('ExecutionMode', 'fixedSpacing', 'Period', 0.25, ...
                                      'BusyMode', 'drop', 'TimerFcn', @(~, ~) obj.pollOnce());
                start(obj.PollTimer);
            end
        end

        function stopListening(obj)
            if ~isempty(obj.PollTimer) && isvalid(obj.PollTimer)
                stop(obj.PollTimer); delete(obj.PollTimer);
            end
            obj.PollTimer = [];
            obj.Listeners = struct('topic', {}, 'callback', {});
        end
    end

    methods (Static, Hidden)
        function c = toNameList(value)
            %TONAMELIST  A row cellstr, which jsonencode always writes as a JSON list:
            %   'z', "z", {'z'} -> ["z"]; {'r1','z','t'} or ["r1" "z" "t"] -> ["r1","z","t"].
            %   A cell wrapped once more ({{'r1','z'}}, as struct() needs) is unwrapped.
            if iscell(value) && numel(value) == 1 && iscell(value{1})
                value = value{1};
            end
            if ischar(value)
                c = {value};
            elseif isstring(value)
                c = cellstr(value(:)');
            elseif iscellstr(value) || (iscell(value) && all(cellfun(@(v) ischar(v) || (isstring(v) && isscalar(v)), value)))
                c = cellfun(@char, value(:)', 'UniformOutput', false);
            else
                error('glados:runMda', 'Expected a loop name or a list of loop names.');
            end
        end
    end

    methods (Access = private)
        function pollOnce(obj)
            try
                [evs, obj.Since] = obj.events(obj.Since, 0.2);
            catch err
                warning('glados:poll', 'event poll failed: %s', err.message);
                return
            end
            for k = 1:numel(evs)
                e = evs{k};
                name = [e.topic '.' e.type];
                for j = 1:numel(obj.Listeners)
                    t = obj.Listeners(j).topic;
                    if strcmp(t, '*') || strcmp(name, t) || strcmp(e.topic, t) || startsWith(name, [t '.'])
                        try
                            obj.Listeners(j).callback(e);
                        catch err
                            warning('glados:callback', 'event callback failed: %s', err.message);
                        end
                    end
                end
            end
        end
    end
end
