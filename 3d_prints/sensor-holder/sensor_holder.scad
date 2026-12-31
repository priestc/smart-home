// Magnetic holder for a Xiaomi LYWSD03MMC, for a steel ledge outdoors.
// The sensor stands upright and lifts out. Its vents (back, near the top) and its screen stay clear.
// Three magnets are sealed in the floor: the print stops when their pockets are done, and prints over them once they're in. Prints as drawn, no supports.
// Render: bash render.sh        All sizes in mm.

// Sensor: 43 x 43 x 12.5 from the product listing, not measured
sensor_w = 43;
sensor_d = 12.5;
clearance = 0.4;     // total, across the width and across the depth
rib       = 0.35;    // crush ribs, sides and back: how far they stick in. Raise if loose

// Magnets: 5 x 2 discs
mag_d = 5;  mag_h = 2;
mag_fit    = 0.25;   // added to the pocket's diameter
mag_x      = [-14, 0, 14];
mag_gap    = 0.2;    // above the magnet, so the nozzle clears it
skin       = 0.4;    // plastic between magnet and door: two 0.2 layers
lid        = 0.8;    // plastic over the magnets

wall     = 2;
front_h  = 5.5;      // above the sensor's bottom edge; the screen starts at about 7
back_h   = 10;       // middle of the back
post_h   = 24;       // all four corners, above the sensor's middle so wind can't tip it out; the vents are at about 39
post_w   = 9;        // back posts, from the outside
lip_w    = 4;        // how far the front posts cover the sensor's face; the screen starts at about 7

$fn = 64;
cw = sensor_w + clearance;  cd = sensor_d + clearance;
ow = cw + 2*wall;           od = cd + 2*wall;
pause_h = skin + mag_h + mag_gap;     // print.toml's pause is one 0.2 layer above this: the first layer of the lid
floor_h = pause_h + lid;
echo(str("Holder: ", ow, " wide, ", od, " deep, ", floor_h + post_h, " tall; pause after ", pause_h));

module body() {
    linear_extrude(floor_h + post_h) offset(2) square([ow - 4, od - 4], center = true);
}

module ribs() {
    h = 9;
    for (s = [-1, 1]) {
        translate([s*(cw/2 + 0.6 - rib), 1, floor_h]) { cylinder(r = 0.6, h = h - 1.5); translate([0, 0, h - 1.5]) cylinder(r1 = 0.6, r2 = 0.1, h = 1.5); }
        translate([s*14, cd/2 + 0.6 - rib, floor_h]) { cylinder(r = 0.6, h = h - 1.5); translate([0, 0, h - 1.5]) cylinder(r1 = 0.6, r2 = 0.1, h = 1.5); }
    }
}

difference() {
    body();
    translate([-cw/2, -cd/2, floor_h]) cube([cw, cd, 100]);
    // open the back between the posts
    translate([-(ow/2 - post_w), 0, floor_h + back_h]) cube([ow - 2*post_w, od, 100]);
    // open the front between the posts, for the screen
    translate([-(cw/2 - lip_w), -od, floor_h + front_h]) cube([cw - 2*lip_w, od, 100]);
    for (x = mag_x) translate([x, 0, skin]) cylinder(d = mag_d + mag_fit, h = mag_h + mag_gap);
    // drains, so rain doesn't stand under the sensor
    for (x = [-7, 7]) translate([x, 0, -1]) cylinder(d = 1.8, h = 10);
}
ribs();
