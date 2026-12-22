/*
 * ptz - turn the Purobot Ultra (T6) camera from the box's own shell.
 *
 * PetKit's app turns the camera during a live view: it sends
 * {"cmd":"ptz_ctrl","payload":{"type":T,"ptz_dir":D}} over Agora RTM to the
 * box's `agora` process, which forwards it to `ctrl` as dispatch message
 * 0x1004 on the POSIX message queue /msg_dispatch_2 (ctrl registers module
 * id 2 and handles 0x1004 in dispatch_handler_pk_motor_ptz_ctrl). `ctrl` owns
 * /dev/motor and does the moving, so sending it that same message keeps its
 * own position bookkeeping, end stops and privacy-mode lock in charge.
 *
 * Without PetKit's cloud there is no Agora session to carry the app's
 * message, so petkit-local runs this on the box (via user_cmd.run_cmd) to
 * put it on the queue directly. See petkit_local/patchers/ptz.py.
 *
 * Message: u16 msg id, u16 source module (7 = agora), then 12 bytes:
 *   i32 type     0 = one small step, 1 = turn (dir 0 stops), 2 = flip
 *   i32 ptz_dir  -1 = left, 0 = stop, 1 = right
 *   i32 user id  the controlling app user; ctrl lets one user steer at a time
 *
 * Build: ./build-ptz.sh (static, musl, MIPS32r2 soft-float).
 */
#include <errno.h>
#include <fcntl.h>
#include <mqueue.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>

#define CTRL_QUEUE "/msg_dispatch_2"
#define MSG_PTZ_CTRL 0x1004
#define SRC_AGORA 7

struct ptz_msg {
    uint16_t msg_id;
    uint16_t src;
    int32_t type;
    int32_t dir;
    int32_t uid;
};

static int usage(void)
{
    fprintf(stderr,
            "usage: ptz left|right|stop|flip|step-left|step-right\n"
            "       ptz raw <type 0|1|2> <dir -1|0|1> [uid]\n");
    return 2;
}

int main(int argc, char **argv)
{
    struct ptz_msg m = { MSG_PTZ_CTRL, SRC_AGORA, 0, 0, 1 };
    const char *a;
    mqd_t q;

    if (argc < 2)
        return usage();
    a = argv[1];
    if (!strcmp(a, "left"))            { m.type = 1; m.dir = -1; }
    else if (!strcmp(a, "right"))      { m.type = 1; m.dir = 1; }
    else if (!strcmp(a, "stop"))       { m.type = 1; m.dir = 0; }
    else if (!strcmp(a, "flip"))       { m.type = 2; m.dir = 0; }
    else if (!strcmp(a, "step-left"))  { m.type = 0; m.dir = -1; }
    else if (!strcmp(a, "step-right")) { m.type = 0; m.dir = 1; }
    else if (!strcmp(a, "raw") && argc >= 4) {
        m.type = atoi(argv[2]);
        m.dir = atoi(argv[3]);
        if (argc >= 5)
            m.uid = atoi(argv[4]);
    } else
        return usage();

    q = mq_open(CTRL_QUEUE, O_WRONLY | O_NONBLOCK);
    if (q == (mqd_t)-1) {
        fprintf(stderr, "ptz: cannot open %s: %s\n", CTRL_QUEUE, strerror(errno));
        return 1;
    }
    if (mq_send(q, (const char *)&m, sizeof m, 0) != 0) {
        fprintf(stderr, "ptz: send failed: %s\n", strerror(errno));
        mq_close(q);
        return 1;
    }
    mq_close(q);
    printf("ptz: sent type=%d dir=%d\n", m.type, m.dir);
    return 0;
}
