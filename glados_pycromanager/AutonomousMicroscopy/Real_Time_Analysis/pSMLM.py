import os
import sys

#Sys insert to allow for proper importing from module via debug
if 'glados_pycromanager' not in sys.modules and 'site-packages' not in __file__:
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..', '..')))

import inspect
import logging

# from shapely import Polygon, affinity
# from shapely import Polygon, affinity

import numpy as np
from scipy.ndimage import convolve1d, gaussian_filter
from skimage.feature.peak import peak_local_max

import glados_pycromanager.GUI.utils as utils
from glados_pycromanager.AutonomousMicroscopy.MainScripts import FunctionHandling
from glados_pycromanager.autonomous.registry import register


# Required function __function_metadata__
# Should have an entry for every function in this file
def __function_metadata__():
    return {
        "pSMLM": {
            "required_kwargs": [
                {"name": "ROIradius", "description": "ROIradius", "default": 3, "type": int}
            ],
            "optional_kwargs": [
                {"name": "stdmult", "description": "stdmult", "default": 2.0, "type": float}
            ],
            "help_string": "phasor-based SMLM.",
            "display_name": "pSMLM version",
            "run_delay": 20,
            "visualise_delay": 100,
            "visualisation_type": "points", #'image', 'points', 'value', or 'shapes'
            "input":[
            ],
            "output":[
            ],
            # A phasor fit over every local maximum, in scipy/skimage/pandas,
            # per frame - exactly the GIL-heavy shape subprocess isolation
            # exists for. See utils.realTimeAnalysis_runInSubprocess.
            "__runInSubprocess__": True,
            # What visualise() reads that run() produces. Note `lastImage` is
            # deliberately NOT mirrored: it is a full frame, and nothing in the
            # main process reads it.
            "__snapshot_attrs__": ["SMLMlocs"],
            #Replayable while scrubbing: visualise() is a pure function of SMLMlocs,
            #which is a handful of KB per frame.
            "__replayable__": True,
        }
    }


def DoGFilter(im,g1,g2):
    #The sigma of the Gaussian filters is specificied for the Difference-of-Gaussian filter
    GaussFilterSigma1 = g1; #Sigma of the first Gaussian Filter (in pixels)
    GaussFilterSigma2 = g2; #Sigma of the second Gaussian Filter (in pixels)

    #We filter the image twice, with both sigma
    #The images are converted to float value to ensure negative numbers during subtraction
    Gauss1FilteredImage = gaussian_filter(im, sigma=GaussFilterSigma1).astype(float);
    Gauss2FilteredImage = gaussian_filter(im, sigma=GaussFilterSigma2).astype(float);
    #The difference of Gaussian is calculaed by subtracting the two images
    return Gauss1FilteredImage-Gauss2FilteredImage

def getLocalPeaks(DoGFilteredImage, ROIradius, stdmult = 2):
    MinValueLocalMax = np.std(DoGFilteredImage)*stdmult
    localpeaks = peak_local_max(DoGFilteredImage,min_distance=ROIradius,threshold_abs = MinValueLocalMax,exclude_border=ROIradius*2,num_peaks=500)
    return localpeaks

#: B-spline (order 3, scale 2) a-trous wavelet kernels, as in ThunderSTORM's default
#: "Wavelet filter (B-Spline)": level 1, and level 2 with one zero between taps.
_BSPLINE_K1 = np.array([1, 4, 6, 4, 1], dtype=float) / 16.0
_BSPLINE_K2 = np.array([1, 0, 4, 0, 6, 0, 4, 0, 1], dtype=float) / 16.0


def bsplineWaveletPlanes(im):
    """Return the first two wavelet planes (F1 = im - V1, F2 = V1 - V2).

    F2 is a band-pass that keeps spot-sized structure and drops a slowly varying
    background, so detection on it does not depend on where in the field a spot is.
    F1 is (mostly) pixel noise; its std sets the threshold.
    """
    im = np.asarray(im, dtype=float)
    v1 = convolve1d(convolve1d(im, _BSPLINE_K1, axis=0, mode='reflect'),
                    _BSPLINE_K1, axis=1, mode='reflect')
    v2 = convolve1d(convolve1d(v1, _BSPLINE_K2, axis=0, mode='reflect'),
                    _BSPLINE_K2, axis=1, mode='reflect')
    return im - v1, v1 - v2


def getLocalPeaks_bspline(im, ROIradius, stdmult = 1.25):
    """Local maxima of wavelet plane F2 above stdmult * std(F1) (ThunderSTORM-style)."""
    f1, f2 = bsplineWaveletPlanes(im)
    threshold = np.std(f1) * float(stdmult)
    if threshold <= 0:
        #A constant frame: no noise, nothing to find (and peak_local_max would
        #otherwise report every pixel of a flat F2).
        return np.empty((0, 2), dtype=int)
    return peak_local_max(f2, min_distance=ROIradius, threshold_abs=threshold,
                          exclude_border=ROIradius*2, num_peaks=500)


def getLocalPeaks_rawIm(im, ROIradius, stdmult = 2):
    MinValueLocalMax = np.std(im)*stdmult
    medianVal = np.median(im)
    localpeaks = peak_local_max(im,min_distance=ROIradius,threshold_abs = medianVal+MinValueLocalMax,exclude_border=ROIradius*2,num_peaks=500)
    return localpeaks

def getLocalizationList(localpeaks, im, ROIradius):
    localization_list = np.zeros((len(localpeaks),2))
    for l in range(0, len(localpeaks)):
        #Extract the ROI
        ROI = im[localpeaks[l,0]-ROIradius:localpeaks[l,0]+ROIradius+1,
                            localpeaks[l,1]-ROIradius:localpeaks[l,1]+ROIradius+1]
        #Get locations from phasor function
        t=phasor_fitting(ROI,ROIradius,[localpeaks[l,0],localpeaks[l,1]] )
        localization_list[l,:] = t
    return localization_list

#Function for phasor fitting
def phasor_fitting(ROI,ROIradius,localpeak):
    #Perform 2D Fourier transform over the complete ROI
    ROI_F = np.fft.fft2(ROI)

    #We have to calculate the phase angle of array entries [0,1] and [1,0] for
    #the sub-pixel x and y values, respectively
    #This phase angle can be calculated as follows:
    xangle = np.arctan(ROI_F[0,1].imag/ROI_F[0,1].real) - np.pi
    #Correct in case it's positive
    if xangle > 0:
        xangle -= 2*np.pi
    #Calculate position based on the ROI radius
    PositionX = abs(xangle)/(2*np.pi/(ROIradius*2+1));

    #Do the same for the Y angle and position
    yangle = np.arctan(ROI_F[1,0].imag/ROI_F[1,0].real) - np.pi
    if yangle > 0:
        yangle -= 2*np.pi
    PositionY = abs(yangle)/(2*np.pi/(ROIradius*2+1));

    #Get the final localization based on the ROI position
    LocalizationX = localpeak[1]-ROIradius+PositionX
    LocalizationY = localpeak[0]-ROIradius+PositionY
    return [LocalizationX, LocalizationY]


#-------------------------------------------------------------------------------------------------------------------------------
#Callable functions
#-------------------------------------------------------------------------------------------------------------------------------
#: How many per-frame DataFrames `_smlm_frames` may hold before they are
#: compacted into one (see pSMLM._append_smlm_frame). Bounds the object count,
#: never the number of localizations.
SMLM_FRAME_COMPACTION_THRESHOLD = 2000


@register("pSMLM.pSMLM")
class pSMLM:
    def __init__(self,core,**kwargs):
        #Check if we have the required kwargs
        class_name = inspect.currentframe().f_locals.get('self', None).__class__.__name__ #type:ignore
        [provided_optional_args, missing_optional_args] = FunctionHandling.argumentChecking(__function_metadata__(),class_name,kwargs) #type:ignore

        self.SMLMlocs = []
        # Per-frame localization DataFrames, concatenated lazily via the fullSMLMlocs
        # property instead of every frame - pd.concat on every run() copies the whole
        # accumulated history each time, making a long session O(n^2) in frame count.
        self._smlm_frames = []
        self.dummyValue = 0
        self.metadatav = []
        self.currentFrame = 0
        try:
            px = core.get_pixel_size_um()
            self.pxsizeum = px if px != 0 else 1
        except Exception:
            self.pxsizeum = 1
        return None

    @property
    def fullSMLMlocs(self):
        import pandas as pd  # deferred: not needed until a frame is analysed
        if not self._smlm_frames:
            return pd.DataFrame()
        return pd.concat(self._smlm_frames, ignore_index=True)

    def _append_smlm_frame(self, frame):
        """Accumulate one frame's localizations, compacting periodically (T-G8).

        `_smlm_frames` grew one DataFrame per frame for the whole session. A
        DataFrame costs a few KB of object overhead no matter how few
        localizations it holds, so a long run's memory ends up dominated by the
        container rather than the data, and `fullSMLMlocs` has to concatenate
        tens of thousands of objects.

        Compacting into a single DataFrame every
        `SMLM_FRAME_COMPACTION_THRESHOLD` frames bounds the list length without
        discarding a single localization -- which matters: these *are* the
        measurement, so a maxlen-style cap would silently throw away data. The
        concat is amortised O(1) per frame.
        """
        import pandas as pd  # deferred: not needed until a frame is analysed
        self._smlm_frames.append(frame)
        if len(self._smlm_frames) >= SMLM_FRAME_COMPACTION_THRESHOLD:
            self._smlm_frames = [pd.concat(self._smlm_frames, ignore_index=True)]

    def run(self,image,metadata,shared_data,core,**kwargs):
        import pandas as pd  # deferred: not needed until a frame is analysed
        # logging.info(f'Starting Updating pSMLM running at time: {time.time()}')
        self.dummyValue = np.random.randint(0, 101)
        locPeaks = getLocalPeaks_rawIm(image, int(kwargs['ROIradius']),stdmult=float(kwargs['stdmult']))
        logging.debug("pSMLM: image min/max/mean=%.1f/%.1f/%.1f, peaks found=%d (ROIradius=%s, stdmult=%s)",
                     image.min(), image.max(), image.mean(), len(locPeaks),
                     kwargs['ROIradius'], kwargs['stdmult'])
        self.SMLMlocs = getLocalizationList(locPeaks, image, 4)*self.pxsizeum
        logging.debug("pSMLM: localizations after phasor fit=%d", len(self.SMLMlocs))
        if len(self.SMLMlocs) > 0:
            logging.debug("pSMLM: loc x range=[%.1f, %.1f], y range=[%.1f, %.1f]",
                         self.SMLMlocs[:, 0].min(), self.SMLMlocs[:, 0].max(),
                         self.SMLMlocs[:, 1].min(), self.SMLMlocs[:, 1].max())
            logging.debug("pSMLM: first 3 locs: %s", self.SMLMlocs[:3])
        
        #Append to full list with frame info.
        #The acquisition's axis names come from the cached dimension map when
        #there is one (T-G8: this used to walk every event of the plan, in pure
        #Python, on every frame), and otherwise from the frame's own Axes - which
        #carry the same names, and are all a subprocess-isolated node has, since
        #shared_data is None there (T-G10).
        axes = (metadata.get('Axes', {}) if metadata else {}) or {}
        _dims = utils.getAcquisitionDimensions(shared_data)
        if _dims is not None:
            self.dimensionOrder, self.n_entries_in_dims, self.uniqueEntriesAllDims = _dims
            axisNames = list(self.uniqueEntriesAllDims.keys())
        else:
            axisNames = list(axes)
        if axisNames:
            column_headers = np.hstack([axisNames, ['x_pos', 'y_pos']])
            mda_values = []
            for v in axisNames:
                mda_values = np.hstack((mda_values, axes.get(v, 0)))
            mda_val_column = np.full((self.SMLMlocs.shape[0], 1), mda_values)
            new_locs_with_mdaVals = np.hstack((mda_val_column, self.SMLMlocs))
        else:
            column_headers = ['x_pos', 'y_pos']
            new_locs_with_mdaVals = self.SMLMlocs
        # Stash this frame's localizations; fullSMLMlocs concatenates them lazily on read.
        self._append_smlm_frame(pd.DataFrame(new_locs_with_mdaVals, columns=column_headers))
        
        self.lastImage = image
        self.lastMetadata = metadata
        
        return f'pSMLM2 result - frame'
    
    def end(self,core,**kwargs):
        self.fullSMLMlocs
        # all_possible_z = set(range(100))  # 0 to 99
        # existing_z = set(self.fullSMLMlocs['z'].unique())
        # missing_z = all_possible_z - existing_z

        # print("Missing z values:")
        # print(sorted(missing_z))
        return
    
    def visualise_init(self): 
        layerName = 'pSMLM'
        layerType = 'points' #layerType has to be from image|labels|points|shapes|surface|tracks|vectors
        self.firstLayerInit = True
        return layerName,layerType
    
    def visualise(self,image,metadata,core,napariLayer,**kwargs):
        # create features for each point
        # features = {
        #     'outputval': self.currentFrame
        # }
        # textv = {
        #     'string': 'f: {outputval:.0f}',
        #     'size': 10,
        #     'color': 'red',
        #     'translation': np.array([0, 0]),
        #     'anchor': 'upper_left',
        # }
        try:
            logging.debug("pSMLM visualise: called, SMLMlocs len=%d, napariLayer type=%s",
                         len(self.SMLMlocs), type(napariLayer).__name__)
            if len(self.SMLMlocs) > 1:
                coords = self.SMLMlocs[:, [1, 0]].copy()  # (N,2): row, col for napari
                ndim = getattr(napariLayer, 'ndim', 2)
                if ndim > 2:
                    try:
                        import napari
                        _viewer = napari.current_viewer()
                        current_step = _viewer.dims.current_step
                        extra = np.array(current_step[:ndim - 2], dtype=float)
                        logging.debug("pSMLM visualise: viewer.dims.current_step=%s, using extra dims=%s",
                                     current_step, extra)
                    except Exception as e:
                        extra = np.zeros(ndim - 2)
                        logging.debug("pSMLM visualise: could not get current_step (%s), using zeros", e)
                    extra_cols = np.tile(extra, (coords.shape[0], 1))
                    coords = np.hstack([extra_cols, coords])
                logging.debug("pSMLM visualise: assigning coords shape=%s, row=[%.1f,%.1f] col=[%.1f,%.1f], ndim=%d",
                             coords.shape, coords[:,-2].min(), coords[:,-2].max(),
                             coords[:,-1].min(), coords[:,-1].max(), ndim)
                napariLayer.data = coords
                logging.debug("pSMLM visualise: data assigned, layer.data.shape=%s, first 3:\n%s",
                             napariLayer.data.shape, napariLayer.data[:3])
            napariLayer.selected_data = []
            try:
                napariLayer.symbol = 'disc'
            except Exception as e:
                logging.debug("pSMLM: symbol failed: %s", e)
            try:
                napariLayer.size = 8
            except Exception as e:
                logging.debug("pSMLM: size failed: %s", e)
            try:
                napariLayer.face_color = [0, 0, 0, 0]  # transparent fill
            except Exception as e:
                logging.debug("pSMLM: face_color failed: %s", e)
            for _attr in ('border_color', 'edge_color'):
                try:
                    setattr(napariLayer, _attr, 'red')
                    break
                except Exception as e:
                    logging.debug("pSMLM: %s failed: %s", _attr, e)
            for _attr in ('border_width', 'edge_width'):
                try:
                    setattr(napariLayer, _attr, 0.05)
                    break
                except Exception as e:
                    logging.debug("pSMLM: %s failed: %s", _attr, e)
        except Exception as exc:
            logging.debug('Issue with pSMLM layer update: %s', exc)
        return napariLayer