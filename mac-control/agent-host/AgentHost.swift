// AgentHost: the one stable app that agent tmux servers are started from, so macOS permission grants (Automation, Accessibility)
// attach to a fixed bundle id and signing identity instead of to a tmux build that changes with every upgrade.
//
//   AgentHost <program> [args...]
// runs the program, then (for tmux) stays alive while that tmux server has sessions, so it remains the responsible app.
import Foundation

func run(_ path: String, _ args: [String]) -> Int32 {
    let p = Process()
    p.executableURL = URL(fileURLWithPath: path)
    p.arguments = args
    do { try p.run() } catch {
        FileHandle.standardError.write("AgentHost: cannot run \(path): \(error)\n".data(using: .utf8)!)
        return 127
    }
    p.waitUntilExit()
    return p.terminationStatus
}

let argv = Array(CommandLine.arguments.dropFirst())
guard let program = argv.first, program.hasPrefix("/") else {
    FileHandle.standardError.write("usage: AgentHost /absolute/program [args...]\n".data(using: .utf8)!)
    exit(2)
}
let rest = Array(argv.dropFirst())
let status = run(program, rest)
if status == 0 && (program as NSString).lastPathComponent == "tmux" {
    // the same server the command went to: keep a leading -L/-S pair
    var server: [String] = []
    if rest.count >= 2 && (rest[0] == "-L" || rest[0] == "-S") { server = Array(rest[0..<2]) }
    while run(program, server + ["list-sessions"]) == 0 { Thread.sleep(forTimeInterval: 60) }
}
exit(status)
