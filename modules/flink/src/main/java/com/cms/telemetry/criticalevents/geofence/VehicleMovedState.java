// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
package com.cms.telemetry.criticalevents.geofence;

import com.cms.telemetry.criticalevents.HoldTracker;

import java.io.Serializable;

/**
 * Keyed state {@code parked-anchor} for {@link VehicleMovedEvaluator} (spec D7), one value per car. A Flink POJO:
 * public no-arg constructor and a getter/setter for every field. The coordinates held here (anchor, last ignition-on
 * location, still-clear location) never leave this state: no episode or evidence carries them (S13).
 */
public final class VehicleMovedState implements Serializable {
    private static final long serialVersionUID = 1L;

    /** Location of the latest ignition-on reading; promoted to the anchor on the next ignition-off reading. */
    private boolean lastOnKnown;
    private double lastOnLat;
    private double lastOnLng;

    /** The parked anchor: set when ignition goes off, cleared when it comes on. */
    private boolean anchorSet;
    private double anchorLat;
    private double anchorLng;

    /** The 60 s open hold and the peak speed (mph) seen while it runs. */
    private HoldTracker openHold = new HoldTracker();
    private double holdPeakMph;

    private boolean open;
    private long openedAtCarMs;
    /** Car time ignition came on while open; -1 = not on. */
    private long ignitionOnSinceMs = -1L;
    /** Car time the car became still (speed 0, same place) while open; -1 = not still. */
    private long stillSinceMs = -1L;
    /** Car time of the newest reading the evaluator took (geofencing T7.2); 0 = none. Readings at or before it are
     *  skipped, so a car-trigger upload's samples and the 15 s feed reach the hold in car-time order, once each. */
    private long lastReadingCarMs;
    /** Car time of the last episode close (CLEARED or EXPIRED) the evaluator made (review g7b c2 W1); 0 = none. A
     *  car-trigger upload's readings at or before it are skipped, so a late upload of a tow whose episode already
     *  closed can't open it again. */
    private long lastCloseCarMs;
    private double stillLat;
    private double stillLng;

    public VehicleMovedState() {}

    public boolean hasAnchor() { return anchorSet; }

    public boolean isLastOnKnown() { return lastOnKnown; }
    public void setLastOnKnown(boolean v) { lastOnKnown = v; }
    public double getLastOnLat() { return lastOnLat; }
    public void setLastOnLat(double v) { lastOnLat = v; }
    public double getLastOnLng() { return lastOnLng; }
    public void setLastOnLng(double v) { lastOnLng = v; }

    public boolean isAnchorSet() { return anchorSet; }
    public void setAnchorSet(boolean v) { anchorSet = v; }
    public double getAnchorLat() { return anchorLat; }
    public void setAnchorLat(double v) { anchorLat = v; }
    public double getAnchorLng() { return anchorLng; }
    public void setAnchorLng(double v) { anchorLng = v; }

    public HoldTracker getOpenHold() { return openHold; }
    public void setOpenHold(HoldTracker v) { openHold = v; }
    public double getHoldPeakMph() { return holdPeakMph; }
    public void setHoldPeakMph(double v) { holdPeakMph = v; }

    public boolean isOpen() { return open; }
    public void setOpen(boolean v) { open = v; }
    public long getOpenedAtCarMs() { return openedAtCarMs; }
    public void setOpenedAtCarMs(long v) { openedAtCarMs = v; }
    public long getIgnitionOnSinceMs() { return ignitionOnSinceMs; }
    public void setIgnitionOnSinceMs(long v) { ignitionOnSinceMs = v; }
    public long getLastCloseCarMs() { return lastCloseCarMs; }
    public void setLastCloseCarMs(long v) { lastCloseCarMs = v; }
    public long getLastReadingCarMs() { return lastReadingCarMs; }
    public void setLastReadingCarMs(long v) { lastReadingCarMs = v; }
    public long getStillSinceMs() { return stillSinceMs; }
    public void setStillSinceMs(long v) { stillSinceMs = v; }
    public double getStillLat() { return stillLat; }
    public void setStillLat(double v) { stillLat = v; }
    public double getStillLng() { return stillLng; }
    public void setStillLng(double v) { stillLng = v; }
}
