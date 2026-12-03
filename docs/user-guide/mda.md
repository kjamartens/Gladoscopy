# Multi-D acquisition

![Multi-D acquisition](../img/MDA_1.png)

The Multi-D acquisition tab covers and extends Micro-Manager's Multi-D acquisition:

- **Dimensions**: which of XY, Z, Channel, Time and Storage to use.
- **Loop order**: the order in which the dimensions are run, and any repeats. See
  [Loop order and repeats](#loop-order-and-repeats).
- **Exposure**: the exposure time, in milliseconds.
- **Time**: the number of time points and the interval (the minimum time between consecutive frames).
  With the pycromanager backends the interval does not combine with XY, Z or Channel, by
  pycromanager's design ([pycro-manager#733](https://github.com/micro-manager/pycro-manager/issues/733)).
- **XY**: a list of stage positions. As in Micro-Manager's position list you can build a grid;
  unlike it, the grid can be oriented in different ways.
- **Z**: a series of steps on one focus stage, set by start and end (**Set** takes the current
  position) and either the number of steps or the step size. **Wait for Z to settle** makes the
  camera wait until the stage has stopped before each burst; leave it off when an external trigger
  drives the camera, so no trigger pulse falls in the gap (not available with the Java backend).
- **Channel**: several channels, each with its own exposure time.
- **Storage**: the folder and file name. Without Storage the acquisition is kept only temporarily and
  deleted afterwards. With the PyMMCorePlus backend the file format is set in *Adv. settings*
  (NDTiff by default, or OME-TIFF / OME-Zarr). **Store metadata** is described
  [below](#store-metadata).
  **Arm camera once (external trigger)** acquires the whole plan as one camera sequence: the
  camera is armed once and stays armed while Z, XY and the channel change between trigger blocks,
  so no trigger is lost to re-arming the camera per z-plane. Use it only when an external trigger
  drives the camera, with all intervals at 0 and one exposure (the panel refuses other plans). Z is
  never waited for, so leave the trigger enough time between blocks for the stage to move.

**Acquire** runs the acquisition and shows it in napari as it comes in.

## Loop order and repeats

The **Loop order** table has one row per enabled dimension, the outermost loop at the top. With
Z above Time, Glados goes to Z position 1, records all time points, moves to Z position 2, records
all time points, and so on. **Move Up** and **Move Down** change the order.

**Add repeat** adds a counted loop above the selected row. A repeat runs the row below it, and
everything inside that, **Count** times. You can add as many as you need and move them anywhere:

| Loop order (top to bottom) | What runs |
|---|---|
| Repeat r1 (10), Z, Time | The whole z-stack with its time points, 10 times. |
| Repeat r2 (3), XY, Repeat r1 (10), Z, Time | At each position: the z-stack 10 times. The whole tour of positions: 3 times. |
| Repeat r3 (2), Channel, Repeat r2 (3), XY, Repeat r1 (10), Z, Time | All of the above for each channel, and all of that twice. |

The line under the table shows the resulting plan and the total number of frames, for example
`r1×10 > z×5 > t×13 = 650 frames`.

Each repeat is an axis of the data, named after its key (`r1`, `r2`, ...): it gets its own slider
in napari and its own axis in the saved NDTiff dataset.

A repeat can have an **Interval (s)**: pass *k* of that loop then starts no earlier than
*k* × interval after its first pass started. Two limits apply:

- Only one loop of a plan can have an interval: the Time dimension or one repeat.
- With the pycromanager backends (Python and Java) the loop with the interval must be the
  outermost one, because pycromanager counts start times from the start of the run. PyMMCorePlus
  has no such limit.

Glados shows a warning under the table, and does not start the acquisition, while a plan breaks
one of these rules. With PyMMCorePlus, a plan with repeats cannot be saved as OME-TIFF or OME-Zarr
(pymmcore-plus would write it as one flat stack); use NDTiff.

Tick **Snake** on a row to make that loop alternate direction: on every other pass of the loops
above it, it runs in reverse. With Repeat r1, Z (snake), Time the z-stack goes bottom to top,
top to bottom, bottom to top, ..., so the stage does not travel back between repeats. The data
keeps each frame's real position: in a reversed pass the Z index still names the plane it was
taken at. Loops below the snaking one are unaffected, and the outermost row has nothing to
alternate, so its box is greyed out.

## Opening an NDTiff acquisition in Fiji

Fiji does not read `NDTiff.index`, so it used to open an NDTiff dataset as one flat stack in
acquisition order. After every MDA saved as NDTiff, Glados now also makes each `.tif` an ImageJ
hyperstack, so **File > Open** (or drag and drop) shows the axes as sliders:

- the fastest-changing axis becomes ImageJ's *channels*, the next one *slices*, the slowest
  *frames*. For `r1 > z > time` that is channels = time, slices = z, frames = r1;
- the pixel size and the Z step are set, in microns.

The pixels, the per-frame metadata and `NDTiff.index` are not changed, so Python and MATLAB NDTiff
readers see the same data. Glados only appends to each `.tif`, and the change can be undone
exactly (`glados_pycromanager.Core.fiji_hyperstack.undo_dataset(folder)`).

The dataset is left as it is (and the log says why) when only one axis varies (it already is a
plain stack), when more than three vary, or when frames are missing (a cancelled run). When the
frames are not stored in axis order, for example a Z loop that alternates direction, File > Open
stops after the first reversed frame; use **File > Import > TIFF Virtual Stack** instead. The
outcome is recorded as `fiji_hyperstack` in `<name>_metadata.json` (`order` is `"file"`, or
`"index (virtual stack)"` when the virtual stack is needed).

To turn it off, uncheck *Make NDTiff datasets open in Fiji as a hyperstack* in Advanced settings.

## Store metadata

With **Store metadata** checked (the default), a saved acquisition gets two extra files in its
own folder (next to the file, for an OME-TIFF):

- `<name>_metadata.json`: the plan (sequence, loop order, repeats), the backend, exposure, pixel
  size, ROI, the Glados version and git commit, and the value of every device property at
  the start of the run.
- `<name>_frames.csv`: one row per frame, with the frame's position on every axis and its
  timestamps.

| Column | Meaning |
|---|---|
| `received_time_ns` | Nanoseconds from the start of the acquisition to the moment Glados received the frame (a monotonic clock). |
| `wall_clock_ns` | The same moment as nanoseconds since 1970 (the system clock). |
| `elapsed_time_ms`, `elapsed_time_ns` | Time since the first frame of the acquisition, taken from the moment Micro-Manager's core received each frame from the camera (microsecond resolution). Use this for frame-to-frame timing. |
| `time_received_by_core` | That moment as a date and time (Micro-Manager's `TimeReceivedByCore` tag). |
| `mm_elapsed_time_ms`, `image_number` | Micro-Manager's `ElapsedTime-ms` and `ImageNumber` tags as reported. Both restart at every hardware-triggered burst, for example at each Z step when the time interval is 0. |
| `exposure_ms`, `x_um`, `y_um`, `z_um` | Exposure and stage position, where the engine reports them. |

`received_time_ns` is when the frame reached Glados, which can be well after the exposure: in a
hardware-triggered burst the frames wait in Micro-Manager's buffer until Glados collects them.
`elapsed_time_ns` does not have that delay.

The two Glados timestamps are also written into each frame's metadata inside the NDTiff dataset
(`Glados_ReceivedTime_ns`, `Glados_WallClock_ns`), and with PyMMCorePlus the summary is stored as
the dataset's summary metadata. This is not possible for OME-TIFF and OME-Zarr, where only the two
files are written, or for the Java backend, whose engine writes the frames itself; there the frame
table is completed from the finished dataset.
