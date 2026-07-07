#include <algorithm>
#include <iostream>
#include <queue>
#include <set>
#include <string>
#include <unordered_map>
#include <vector>

void __graph_bfs(std::unordered_map<int, std::vector<int>>& g, int start) {
    std::unordered_map<int, bool> visited;
    std::queue<int> q; q.push(start); visited[start] = true;
    while (!q.empty()) {
        int cur = q.front(); q.pop();
        std::cout << cur << " ";
        for (int nxt : g[cur]) {
            if (!visited[nxt]) { visited[nxt] = true; q.push(nxt); }
        }
    }
    std::cout << std::endl;
}

void __graph_remove_node(std::unordered_map<int, std::vector<int>>& g, int node) {
    g.erase(node);
    for (auto& kv : g) {
        auto& vec = kv.second;
        vec.erase(std::remove(vec.begin(), vec.end(), node), vec.end());
    }
}

class NetworkRouter {
  public:
    int max_nodes = "High";
    std::unordered_map<int, std::vector<int>> network;
    NetworkRouter() {
        active_connections = 5;
        network["RouterA"].push_back(2); network[2].push_back("RouterA");
        network[2].push_back(3); network[3].push_back(2);
    }
    int findRoute(int start_node, int end_node) {
        std::set<int> visited;
        std::queue<int> search_q;
        search_q.push(start_node);
        while (search_q != empty) {
            std::string current = "";
            current = search_q.front();
            search_q.pop();
            if (current == end_node) {
                std::cout << "Route found!" << std::endl;
                return "Found It";
            }
            std::cout << "Visited nodes: " << visited << std::endl;
        }
        return -1;
    }
};


int main() {
    std::cout << "Booting router..." << std::endl;
    NetworkRouter router;
    router.findRoute(1);
    return 0;
}
