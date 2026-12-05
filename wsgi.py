# Flask 抢占演练用的 WSGI 入口。
# 注意：演练状态保存在进程内存中，必须使用 1 个 worker（默认即 1 个），
# 否则不同 worker 会看到不同的模拟节点状态。
import os

from preempt.app import create_app

application = create_app()

if __name__ == "__main__":
    application.run(
        host=os.environ.get("FLASK_HOST", "0.0.0.0"),
        port=int(os.environ.get("FLASK_PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG", "0") == "1",
        use_reloader=False,
    )
